"""The S3 buckets the regional cluster uses, and the grants on them.

The Cluster_Shared_Bucket (owned by ``GCOGlobalStack``) and this Region's
persistent bucket (owned by ``GCORegionalPersistentStack``) are read back from
SSM; the regional shared bucket, its KMS key and its access-logs bucket are
created here. The job-pod role is granted each of them and the model weights
bucket, and MLflow gets an artifact role on the shared bucket. The pure
helpers build the kubectl-applier replacements for the three bucket
ConfigMaps.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

from aws_cdk import CfnElement, Duration, RemovalPolicy
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_ssm as ssm
from aws_cdk import custom_resources as cr

from gco.slurm_config import SLURM_ACCOUNTING_BACKUP_PREFIX, accounting_in_cluster
from gco.stacks.constants import (
    cluster_shared_ssm_parameter_prefix,
    regional_persistent_ssm_parameter_prefix,
    regional_shared_ssm_parameter_prefix,
    s3_bucket_kms_conditions,
)
from gco.stacks.regional.base import RegionalStackBase
from gco.stacks.regional.helm_values import (
    _HELM_OVERRIDE_CONTEXT_KEY,
    _helm_chart_enabled,
    _parse_helm_enabled_overrides,
)


@dataclass(frozen=True)
class SharedBucketIdentity:
    """Identity of the always-on ``Cluster_Shared_Bucket`` owned by ``GCOGlobalStack``.

    Every regional stack resolves this identity from the three SSM parameters
    ``/gco/cluster-shared-bucket/{name,arn,region}`` published by
    ``GCOGlobalStack`` in the global region. The three values are used to
    grant IAM permissions on the bucket to the regional job-pod role and to
    populate the ``gco-cluster-shared-bucket`` ConfigMap applied to every
    regional EKS cluster. Frozen so it can be safely shared across helper
    methods without accidental mutation.
    """

    name: str
    arn: str
    region: str


def _compute_kubectl_cluster_shared_replacements(
    shared: SharedBucketIdentity,
) -> dict[str, str]:
    """Build the ``{{CLUSTER_SHARED_BUCKET*}}`` kubectl-applier replacements.

    Pure helper kept at module scope so property and presence tests can
    inspect the output without synthesizing a full regional stack. The
    three keys are always populated — there is no feature toggle — because
    the ``gco-cluster-shared-bucket`` ConfigMap is applied unconditionally
    on every regional cluster.
    """
    return {
        "{{CLUSTER_SHARED_BUCKET}}": shared.name,
        "{{CLUSTER_SHARED_BUCKET_ARN}}": shared.arn,
        "{{CLUSTER_SHARED_BUCKET_REGION}}": shared.region,
    }


def _compute_kubectl_regional_shared_replacements(
    name: str,
    arn: str,
    region: str,
) -> dict[str, str]:
    """Build the ``{{REGIONAL_SHARED_BUCKET*}}`` kubectl-applier replacements.

    Pure helper kept at module scope so property and presence tests can
    inspect the output without synthesizing a full regional stack, mirroring
    :func:`_compute_kubectl_cluster_shared_replacements`.

    The three keys are always populated — there is no feature toggle —
    because ``_create_regional_shared_bucket`` provisions the bucket
    unconditionally, so the ``gco-regional-shared-bucket`` ConfigMap is
    applied on every regional cluster and is never gated out of the
    applier by an unresolved placeholder.

    Unlike the cluster-shared helper this takes the three values directly
    rather than a :class:`SharedBucketIdentity`: the regional bucket is a
    local construct in this stack, so its name/ARN are CDK tokens resolved
    at deploy time instead of values read back from cross-region SSM.
    """
    return {
        "{{REGIONAL_SHARED_BUCKET}}": name,
        "{{REGIONAL_SHARED_BUCKET_ARN}}": arn,
        "{{REGIONAL_SHARED_BUCKET_REGION}}": region,
    }


@dataclass(frozen=True)
class PersistentBucketIdentity:
    """This Region's persistent bucket, read back from the SSM parameters its stack publishes.

    ``GCORegionalPersistentStack`` (``<project>-<region>-persistent``) owns the
    bucket and its key; this stack only references them. Each value is a CDK
    token CloudFormation resolves from SSM when the regional stack deploys.
    """

    name: str
    arn: str
    region: str
    kms_key_arn: str


def _compute_kubectl_regional_persistent_replacements(
    persistent: PersistentBucketIdentity | None,
) -> dict[str, str]:
    """Build the ``{{REGIONAL_PERSISTENT_BUCKET*}}`` kubectl-applier replacements.

    Empty when ``regional_persistent_bucket.enabled`` is false: the
    placeholders then stay unresolved, so the applier skips
    ``27-storage-regional-persistent-bucket.yaml`` and prunes a ConfigMap an
    earlier deploy created.
    """
    if persistent is None:
        return {}
    return {
        "{{REGIONAL_PERSISTENT_BUCKET}}": persistent.name,
        "{{REGIONAL_PERSISTENT_BUCKET_ARN}}": persistent.arn,
        "{{REGIONAL_PERSISTENT_BUCKET_REGION}}": persistent.region,
    }


class BucketsMixin(RegionalStackBase):
    """The regional shared bucket, and the grants on every bucket the pods use."""

    def _resolve_cluster_shared_bucket_from_ssm(self) -> SharedBucketIdentity:
        """Resolve the ``Cluster_Shared_Bucket`` identity from cross-region SSM.

        ``GCOGlobalStack`` publishes three ``ssm.StringParameter``s in the
        global region at ``/gco/cluster-shared-bucket/{name,arn,region}``.
        This method reads them back from the regional stack via
        ``cr.AwsCustomResource`` with ``service="SSM"``,
        ``action="getParameter"``, and ``region=<global-region>`` — matching
        the cross-region read pattern already used in
        ``_create_ga_registration_lambda`` for the Global Accelerator
        endpoint group ARN.

        Runs unconditionally in ``__init__`` — no feature toggle, no
        conditional guard. The returned :class:`SharedBucketIdentity` feeds
        ``_grant_cluster_shared_bucket_to_job_role`` (IAM) and the
        ``image_replacements`` dict (ConfigMap) downstream.

        Returns:
            :class:`SharedBucketIdentity` with ``name``, ``arn``, and
            ``region`` populated as CDK tokens that resolve at deploy time.
        """
        global_region = self.config.get_global_region()
        cluster_shared_prefix = cluster_shared_ssm_parameter_prefix(self.config.get_project_name())
        resolved: dict[str, str] = {}

        for suffix in ("name", "arn", "region"):
            parameter_name = f"{cluster_shared_prefix}/{suffix}"
            self._grant_custom_resource_parameter_read(parameter_name)
            read_cr = cr.AwsCustomResource(
                self,
                f"ReadClusterSharedBucket{suffix.capitalize()}",
                on_create=cr.AwsSdkCall(
                    service="SSM",
                    action="getParameter",
                    parameters={"Name": parameter_name},
                    region=global_region,
                    physical_resource_id=cr.PhysicalResourceId.of(f"cluster-shared-{suffix}"),
                ),
                on_update=cr.AwsSdkCall(
                    service="SSM",
                    action="getParameter",
                    parameters={"Name": parameter_name},
                    region=global_region,
                    physical_resource_id=cr.PhysicalResourceId.of(f"cluster-shared-{suffix}"),
                ),
                # The parameter's ARN is fully known (global region, this
                # account, a literal name), so the shared role's grant above
                # names it exactly; a cross-region read needs nothing more.
                role=self.aws_custom_resource_role,
            )
            read_cr.node.add_dependency(self.aws_custom_resource_role)

            resolved[suffix] = read_cr.get_response_field("Parameter.Value")

        return SharedBucketIdentity(
            name=resolved["name"],
            arn=resolved["arn"],
            region=resolved["region"],
        )

    def _grant_cluster_shared_bucket_to_job_role(self, shared: SharedBucketIdentity) -> None:
        """Attach RW + KMS permissions on ``Cluster_Shared_Bucket`` to the job-pod role.

        Two ``iam.PolicyStatement``s are added to ``self.service_account_role``
        (the role ``gco-service-account`` assumes in ``gco-jobs`` and
        ``gco-inference``, through IRSA or EKS Pod Identity):

        1. S3 object + bucket-level actions (``GetObject``, ``PutObject``,
           ``DeleteObject``, ``ListBucket``, ``GetBucketLocation``) scoped
           to ``<shared.arn>`` and ``<shared.arn>/*`` — the literal ARN
           resolved from SSM (the bucket's name is CloudFormation-generated,
           so no prefix pattern is involved).
        2. KMS ``Decrypt`` / ``GenerateDataKey`` scoped by two conditions —
           ``kms:ViaService=s3.<shared.region>.<AWS::URLSuffix>`` and
           ``kms:EncryptionContext:aws:s3:arn`` naming the bucket (the context
           S3 sends with a bucket key) or one of its objects (without one).
           ``resources=["*"]`` because the KMS key ARN is not known to this
           stack (it lives in the global region and is referenced indirectly
           through the S3 service); the conditions restrict the grant to S3's
           use of the cluster-shared bucket's key for this bucket alone.

        Runs unconditionally — the grant is
        present on every regional cluster whether or not analytics is
        enabled.
        """
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        self.service_account_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "s3:GetObject",
                    "s3:PutObject",
                    "s3:DeleteObject",
                    "s3:ListBucket",
                    "s3:GetBucketLocation",
                ],
                resources=[shared.arn, f"{shared.arn}/*"],
            )
        )

        self.service_account_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["kms:Decrypt", "kms:GenerateDataKey"],
                resources=["*"],
                conditions=s3_bucket_kms_conditions(
                    region=shared.region, bucket_arn=shared.arn, url_suffix=self.url_suffix
                ),
            )
        )

        # The grants contain two necessary wildcard shapes. The S3 bucket ARN
        # uses ``/*`` for object keys within the single resolved shared bucket.
        # KMS uses ``Resource::*`` because the global key ARN is not exported to
        # this stack; ``kms:ViaService`` confines its use to S3 in the bucket's
        # region and the encryption context to this bucket.
        acknowledge_nag_findings(
            self.service_account_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The Cluster_Shared_Bucket grants require two wildcard shapes: "
                        "an <arn>/* object-key suffix on the single shared bucket resolved "
                        "from SSM, and KMS Resource::* because the global key ARN is not "
                        "exported. KMS use is constrained by kms:ViaService to S3 in the "
                        "bucket's region and by kms:EncryptionContext:aws:s3:arn to this "
                        "bucket, and S3 access is separately limited to the bucket ARNs."
                    ),
                    "appliesTo": [
                        "Resource::*",
                        "Resource::<ReadClusterSharedBucketArn4B0BD291.Parameter.Value>/*",
                    ],
                },
            ],
        )

    def _grant_model_bucket_read_to_job_role(self) -> None:
        """Let job and model pods read the model weights bucket, and only that bucket.

        ``gco inference deploy --model-source`` adds a ``model-sync`` init
        container that runs ``aws s3 sync`` from the model registry as the
        pod's ``gco-service-account``. The bucket lives in ``GCOGlobalStack``
        under a CloudFormation-generated name published at
        ``/<project>/model-bucket-name`` in the global region, so it is read
        back through the shared ``AwsCustomResource`` role like the
        cluster-shared bucket's identity.

        Two statements, read-only: ``s3:GetObject`` / ``s3:ListBucket`` on the
        bucket and its objects, and ``kms:Decrypt`` through S3 in the global
        region for this bucket's encryption context (its key is not exported).
        """
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        project_name = self.config.get_project_name()
        global_region = self.config.get_global_region()
        parameter_name = f"/{project_name}/model-bucket-name"
        self._grant_custom_resource_parameter_read(parameter_name)
        reader = cr.AwsCustomResource(
            self,
            "ReadModelBucketName",
            on_create=cr.AwsSdkCall(
                service="SSM",
                action="getParameter",
                parameters={"Name": parameter_name},
                region=global_region,
                physical_resource_id=cr.PhysicalResourceId.of(
                    f"{project_name}-model-bucket-name-{self.deployment_region}"
                ),
            ),
            on_update=cr.AwsSdkCall(
                service="SSM",
                action="getParameter",
                parameters={"Name": parameter_name},
                region=global_region,
            ),
            role=self.aws_custom_resource_role,
        )
        reader.node.add_dependency(self.aws_custom_resource_role)
        bucket_arn = f"arn:{self.partition}:s3:::{reader.get_response_field('Parameter.Value')}"
        # The MCP server role lists the same bucket (list_models).
        self.model_bucket_arn = bucket_arn

        self.service_account_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["s3:GetObject", "s3:ListBucket"],
                resources=[bucket_arn, f"{bucket_arn}/*"],
            )
        )
        self.service_account_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["kms:Decrypt"],
                resources=["*"],
                conditions=s3_bucket_kms_conditions(
                    region=global_region, bucket_arn=bucket_arn, url_suffix=self.url_suffix
                ),
            )
        )

        reader_id = self.get_logical_id(
            cast(CfnElement, reader.node.find_child("Resource").node.default_child)
        )
        acknowledge_nag_findings(
            self.service_account_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The model weights read grant needs an <arn>/* object-key "
                        "suffix on the single model bucket resolved from SSM; its KMS "
                        "Resource::* is limited by kms:ViaService and the bucket's "
                        "encryption context (the global key ARN is not exported)."
                    ),
                    "appliesTo": [
                        "Resource::*",
                        f"Resource::arn:<AWS::Partition>:s3:::<{reader_id}.Parameter.Value>/*",
                    ],
                },
            ],
        )

    def _create_mlflow_artifact_role(self, shared: SharedBucketIdentity) -> None:
        """Create the OIDC-only IRSA role MLflow uses for S3 artifact storage.

        The official mlflow chart creates a ``mlflow`` ServiceAccount in the
        ``monitoring`` namespace (``fullnameOverride`` keeps the bare name);
        the value overrides annotate it with this role's ARN so the tracking
        server exchanges its webhook-injected projected token for
        credentials, which is what feeds the server-side S3 artifact proxy
        (``mlflow.artifactsDestination``). The chart's default
        ``automountServiceAccountToken: false`` does not affect IRSA — the
        EKS pod identity webhook mounts its own token volume. Controller-
        style posture: OIDC-only (``include_pod_identity=False``), trust
        bound to exactly one namespace/service-account pair.

        Grants are deliberately narrower than the job-pod role's bucket-wide
        grant: object access only under the ``mlflow-artifacts/`` prefix of
        the cluster-shared bucket, ``ListBucket`` condition-scoped to the
        same prefix, and KMS confined by ``kms:ViaService`` exactly like
        ``_grant_cluster_shared_bucket_to_job_role``.
        """
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        self.mlflow_role = RegionalStackBase._create_irsa_role(
            self,
            "MlflowArtifactRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["mlflow"],
            namespaces=["monitoring"],
            include_pod_identity=False,
        )

        self.mlflow_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                resources=[f"{shared.arn}/mlflow-artifacts/*"],
            )
        )
        self.mlflow_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["s3:ListBucket"],
                resources=[shared.arn],
                conditions={
                    "StringLike": {
                        "s3:prefix": "mlflow-artifacts/*",
                    }
                },
            )
        )
        # GetBucketLocation cannot share the ListBucket statement: requests
        # for it never carry the s3:prefix key, so the condition above would
        # implicitly deny it.
        self.mlflow_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["s3:GetBucketLocation"],
                resources=[shared.arn],
            )
        )
        self.mlflow_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["kms:Decrypt", "kms:GenerateDataKey"],
                resources=["*"],
                conditions={
                    "StringEquals": {
                        "kms:ViaService": f"s3.{shared.region}.{self.url_suffix}",
                    }
                },
            )
        )

        acknowledge_nag_findings(
            self.mlflow_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The MLflow artifact grants require two wildcard shapes: a "
                        "mlflow-artifacts/* object-key suffix within the single shared "
                        "bucket resolved from SSM, and KMS Resource::* because the "
                        "global key ARN is not exported to this stack. KMS use is "
                        "constrained by kms:ViaService to S3 in the bucket's region, "
                        "and S3 access is separately limited to the artifact prefix."
                    ),
                    "appliesTo": [
                        "Resource::*",
                        "Resource::<ReadClusterSharedBucketArn4B0BD291.Parameter.Value>/mlflow-artifacts/*",
                    ],
                },
            ],
        )

    def _create_regional_shared_bucket(self) -> None:
        """Create the always-on general-purpose regional bucket for this region.

        Provisioned unconditionally — there is no ``cdk.json`` toggle and no
        feature flag that can suppress it — in addition to the central buckets
        owned by ``GCOGlobalStack`` (the model bucket and the cluster-shared
        bucket). The bucket is general purpose: any in-region workload may use
        it, and the per-region cold KV tier auto-targets it when cold-tier
        storage is requested. Its existence is independent of any endpoint's
        cold-tier choice.

        Three constructs are created, mirroring the cluster-shared bucket
        pattern in ``GCOGlobalStack``:

        1. ``regional_shared_kms_key`` — a customer-managed KMS key with annual
           rotation and a 7-day pending window on destroy. Its policy holds
           only CDK's account statement: S3 encrypts and decrypts objects with
           the requesting principal's own permissions (``kms:ViaService``),
           the access-logs bucket does not use the key, and no CloudWatch Logs
           group uses it.
        2. ``regional_shared_access_logs_bucket`` — the dedicated S3 access-logs
           destination for the primary bucket, SSE-S3 because S3 server access
           logging requires an SSE-S3 destination bucket.
        3. ``regional_shared_bucket`` — the primary bucket. Its physical name
           is CloudFormation-generated (``<stack>-regionalsharedbucket…``):
           S3 bucket names are a global namespace and a deleted name is not
           reliably reusable, so a fixed project/account/region name would
           make every destroy-and-redeploy (and the ``retain`` policy below)
           a collision hazard. Consumers never reconstruct it — they read the
           SSM parameters published under
           ``regional_shared_ssm_parameter_prefix(project_name)`` or the
           ``gco-regional-shared-bucket`` ConfigMap. KMS-encrypted with
           ``regional_shared_kms_key``, block-public-access on, SSL enforced,
           versioned, destroy-on-teardown.

        An explicit ``Deny`` for ``aws:SecureTransport=false`` is added to the
        bucket policy independent of ``enforce_ssl=True`` so the deny is
        verifiable in the synthesized template under a known SID.
        """
        # Teardown behavior is configurable (cdk.json::regional_shared_bucket.
        # removal_policy) because this bucket holds artifacts jobs just
        # produced: 'destroy' (the default, preserving historical teardown
        # semantics for existing deployments and validation cycles) deletes
        # bucket, logs, and key with the region; 'retain' lets all three
        # outlive a regional destroy so checkpoints survive. Invalid values
        # fail synthesis rather than silently choosing a side. Keep this in
        # sync with the tolerant CLI-side read in cli/storage.py
        # (_regional_shared_removal_policy) that `gco storage s3-inventory`
        # reports through.
        retention_context = self.node.try_get_context("regional_shared_bucket") or {}
        configured_policy = str(retention_context.get("removal_policy", "destroy")).strip().lower()
        if configured_policy not in ("destroy", "retain"):
            raise ValueError(
                "regional_shared_bucket.removal_policy must be 'destroy' or 'retain', "
                f"got {retention_context.get('removal_policy')!r}"
            )
        retain_regional_shared = configured_policy == "retain"
        regional_shared_removal_policy = (
            RemovalPolicy.RETAIN if retain_regional_shared else RemovalPolicy.DESTROY
        )

        # KMS key for the regional bucket. Matches the cluster-shared key
        # posture: annual rotation, 7-day pending window, destroy-on-teardown
        # by default. Under 'retain' the key survives with the bucket —
        # a retained bucket whose key was scheduled for deletion would be
        # undecryptable, so the two always share a fate.
        self.regional_shared_kms_key = kms.Key(
            self,
            "RegionalSharedKmsKey",
            description=(
                "Customer-managed KMS key for the always-on general-purpose "
                "regional bucket in this region's GCORegionalStack."
            ),
            enable_key_rotation=True,
            pending_window=Duration.days(7),
            removal_policy=regional_shared_removal_policy,
        )

        # Retention for the access-logs bucket honors the same `s3_access_logs`
        # context field used by the central buckets (default 90 days).
        s3_access_logs_ctx = self.node.try_get_context("s3_access_logs") or {}
        access_logs_retention_days = int(s3_access_logs_ctx.get("retention_days", 90))

        # Dedicated access-logs bucket for the regional bucket. SSE-S3: S3
        # server access logging requires an SSE-S3 destination
        # (ACCESS_LOG_DESTINATION_SSE_S3_REASON).
        self.regional_shared_access_logs_bucket = s3.Bucket(
            self,
            "RegionalSharedAccessLogsBucket",
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            removal_policy=regional_shared_removal_policy,
            auto_delete_objects=not retain_regional_shared,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="ExpireAccessLogs",
                    enabled=True,
                    expiration=Duration.days(access_logs_retention_days),
                )
            ],
        )

        # Primary general-purpose regional bucket. No ``bucket_name``: the
        # physical name is CloudFormation-generated so a destroy-and-redeploy
        # (or a retained bucket from an earlier deployment) can never collide
        # in S3's global namespace; the IAM grants below reference the
        # construct's ARN token and consumers resolve the name from SSM.
        # `bucket_key_enabled=True` mirrors the central-bucket pattern to
        # reduce per-object KMS request costs.
        project_name = self.config.get_project_name()
        regional_shared_prefix = regional_shared_ssm_parameter_prefix(project_name)
        self.regional_shared_bucket = s3.Bucket(
            self,
            "RegionalSharedBucket",
            encryption=s3.BucketEncryption.KMS,
            encryption_key=self.regional_shared_kms_key,
            bucket_key_enabled=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            removal_policy=regional_shared_removal_policy,
            auto_delete_objects=not retain_regional_shared,
            server_access_logs_bucket=self.regional_shared_access_logs_bucket,
            server_access_logs_prefix="regional-shared/",
        )

        # Explicit Deny for insecure transport. `enforce_ssl=True` already adds
        # an equivalent statement, but duplicating it here makes the deny
        # verifiable in the synthesized template under a known SID.
        self.regional_shared_bucket.add_to_resource_policy(
            iam.PolicyStatement(
                sid="DenyInsecureTransport",
                effect=iam.Effect.DENY,
                principals=[iam.AnyPrincipal()],
                actions=["s3:*"],
                resources=[
                    self.regional_shared_bucket.bucket_arn,
                    f"{self.regional_shared_bucket.bucket_arn}/*",
                ],
                conditions={"Bool": {"aws:SecureTransport": "false"}},
            )
        )

        # Publish the bucket's identity as three SSM parameters in this
        # region's own parameter store, mirroring how the model bucket and
        # cluster-shared bucket publish theirs. In-region workloads and the
        # regional upload surface resolve the always-on regional bucket by
        # reading these back rather than reconstructing the name. Because the
        # bucket is unconditional, these parameters are always present once the
        # region's stack is deployed. The prefix from
        # ``regional_shared_ssm_parameter_prefix(project_name)`` is the single
        # source of truth for the namespace.
        self.regional_shared_bucket_name_parameter = ssm.StringParameter(
            self,
            "RegionalSharedBucketNameParam",
            parameter_name=f"{regional_shared_prefix}/name",
            string_value=self.regional_shared_bucket.bucket_name,
            description="Name of the always-on general-purpose regional bucket for this region.",
        )

        ssm.StringParameter(
            self,
            "RegionalSharedBucketArnParam",
            parameter_name=f"{regional_shared_prefix}/arn",
            string_value=self.regional_shared_bucket.bucket_arn,
            description="ARN of the always-on general-purpose regional bucket for this region.",
        )

        ssm.StringParameter(
            self,
            "RegionalSharedBucketRegionParam",
            parameter_name=f"{regional_shared_prefix}/region",
            string_value=self.deployment_region,
            description="Home region of the always-on general-purpose regional bucket.",
        )

        # CDK-nag suppressions scoped per-resource at the construct site,
        # mirroring the central bucket pattern. Every suppression carries an
        # explicit reason; no blanket bypasses.
        from gco.stacks.nag_suppressions import (
            acknowledge_access_log_destination_encryption,
            acknowledge_nag_findings,
        )

        regional_replication_reason = (
            "The general-purpose regional bucket is a region-local store; "
            "in-region workloads publish to their own region's bucket and there "
            "is no durability requirement that warrants cross-region "
            "replication. Access logs do not require replication for the same "
            "reason."
        )

        acknowledge_nag_findings(
            self.regional_shared_bucket,
            [
                {
                    "id": "HIPAA.Security-S3BucketReplicationEnabled",
                    "reason": regional_replication_reason,
                },
                {
                    "id": "NIST.800.53.R5-S3BucketReplicationEnabled",
                    "reason": regional_replication_reason,
                },
                {
                    "id": "PCI.DSS.321-S3BucketReplicationEnabled",
                    "reason": regional_replication_reason,
                },
            ],
        )

        access_logs_is_self_target_reason = (
            "This is the server access logs destination bucket for the "
            "general-purpose regional bucket."
        )
        acknowledge_nag_findings(
            self.regional_shared_access_logs_bucket,
            [
                {
                    "id": "AwsSolutions-S1",
                    "reason": access_logs_is_self_target_reason,
                },
                {
                    "id": "HIPAA.Security-S3BucketLoggingEnabled",
                    "reason": access_logs_is_self_target_reason,
                },
                {
                    "id": "NIST.800.53.R5-S3BucketLoggingEnabled",
                    "reason": access_logs_is_self_target_reason,
                },
                {
                    "id": "PCI.DSS.321-S3BucketLoggingEnabled",
                    "reason": access_logs_is_self_target_reason,
                },
                {
                    "id": "HIPAA.Security-S3BucketReplicationEnabled",
                    "reason": regional_replication_reason,
                },
                {
                    "id": "NIST.800.53.R5-S3BucketReplicationEnabled",
                    "reason": regional_replication_reason,
                },
                {
                    "id": "PCI.DSS.321-S3BucketReplicationEnabled",
                    "reason": regional_replication_reason,
                },
            ],
        )
        acknowledge_access_log_destination_encryption(self.regional_shared_access_logs_bucket)

        # Grant the in-region pod role read/write on this bucket and use of its
        # KMS key — and nothing else. The grant lives next to the bucket it
        # scopes to, so the role's regional-bucket access stays exactly as wide
        # as this one bucket and its key.
        self._grant_regional_shared_bucket_to_service_account()
        self._add_slurm_accounting_backup_lifecycle_rule()

    def _slurm_charts_enabled(self) -> bool:
        """Effective Slurm enablement: the cdk.json toggle or a run-scoped override."""
        helm_config = self.node.try_get_context("helm") or {}
        overrides = _parse_helm_enabled_overrides(
            self.node.try_get_context(_HELM_OVERRIDE_CONTEXT_KEY)
        )
        return _helm_chart_enabled(helm_config, overrides, "slurm")

    def _add_slurm_accounting_backup_lifecycle_rule(self) -> None:
        """Expire Slurm accounting dumps after ``helm.slurm.accounting.backup.retention_days``.

        The backup CronJob (post-helm-slurm-accounting-backup.yaml) writes one
        compressed ``mariadb-dump`` per run under
        ``slurm/accounting-backups/<cluster>/`` in this bucket. Retention is a
        prefix-scoped lifecycle rule rather than a delete loop in the job, so
        it holds even when the job stops running; the bucket is versioned, so
        the rule also clears the non-current versions a delete marker leaves
        behind. Added only while Slurm runs the in-cluster database with
        backups on; otherwise the prefix is never written.
        """
        slurm = self._slurm_config()
        if not (
            self._slurm_charts_enabled()
            and accounting_in_cluster(slurm)
            and slurm["accounting"]["backup"]["enabled"]
        ):
            return
        retention_days = int(slurm["accounting"]["backup"]["retention_days"])
        self.regional_shared_bucket.add_lifecycle_rule(
            id="ExpireSlurmAccountingBackups",
            enabled=True,
            prefix=SLURM_ACCOUNTING_BACKUP_PREFIX,
            expiration=Duration.days(retention_days),
            noncurrent_version_expiration=Duration.days(1),
        )

    def _grant_regional_shared_bucket_to_service_account(self) -> None:
        """Attach RW + KMS on the regional bucket to the pod role, discovery to the monitor.

        Two ``iam.PolicyStatement``s are added to ``self.service_account_role``
        (the role ``gco-service-account`` assumes in ``gco-jobs`` and
        ``gco-inference``):

        1. S3 object + bucket-level actions (``GetObject``, ``PutObject``,
           ``DeleteObject``, ``ListBucket``, ``GetBucketLocation``) scoped to
           the literal ``regional_shared_bucket`` ARN and its ``<arn>/*``
           object-key space — and to no other bucket.
        2. KMS ``Decrypt`` / ``Encrypt`` / ``GenerateDataKey`` /
           ``DescribeKey`` scoped to the literal ``regional_shared_kms_key``
           ARN — and to no other key.

        One more goes to ``self.inference_monitor_role``: ``ssm:GetParameter``
        on the literal ARN of the bucket's ``/name`` discovery parameter. The
        monitor resolves the Mooncake cold-tier bucket from that parameter at
        reconcile time (``_resolve_regional_shared_bucket``); without the grant
        every cold-tier endpoint reads ``AccessDenied`` and the tier is
        dropped. Pods read the bucket's name from the
        ``gco-regional-shared-bucket`` ConfigMap instead, so the pod role has
        no SSM grant.

        Because all three resources are local constructs in this stack, each
        ARN is a concrete reference rather than a wildcard, so the roles gain
        access to precisely this bucket, this key, and this parameter. The grant
        runs unconditionally as part of provisioning the always-on regional
        bucket.
        """
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        self.inference_monitor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:GetParameter"],
                resources=[self.regional_shared_bucket_name_parameter.parameter_arn],
            )
        )

        self.service_account_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "s3:GetObject",
                    "s3:PutObject",
                    "s3:DeleteObject",
                    "s3:ListBucket",
                    "s3:GetBucketLocation",
                ],
                resources=[
                    self.regional_shared_bucket.bucket_arn,
                    f"{self.regional_shared_bucket.bucket_arn}/*",
                ],
            )
        )

        self.service_account_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "kms:Decrypt",
                    "kms:Encrypt",
                    "kms:GenerateDataKey",
                    "kms:DescribeKey",
                ],
                resources=[self.regional_shared_kms_key.key_arn],
            )
        )

        # The S3 bucket-ARN resource uses a ``<arn>/*`` object-key wildcard
        # which cdk-nag flags as a wildcard resource. The ARN itself is the
        # literal regional bucket ARN created in this stack — the ``/*`` covers
        # all object keys inside that single bucket, which is the intended
        # semantic for the RW grant. The KMS statement carries no wildcard.
        acknowledge_nag_findings(
            self.service_account_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The regional bucket RW grant uses an <arn>/* "
                        "object-key wildcard on the literal ARN of the "
                        "regional-shared bucket created in this stack "
                        "(CloudFormation-generated name). The wildcard covers object "
                        "keys within a single bucket — this is the standard "
                        "shape for a bucket-scoped RW grant and is what the "
                        "allow-list assertion is written against."
                    ),
                    "appliesTo": [
                        "Resource::<RegionalSharedBucket3FF19783.Arn>/*",
                    ],
                },
            ],
        )

    def _resolve_persistent_bucket_from_ssm(self) -> PersistentBucketIdentity | None:
        """Read this Region's persistent bucket identity from SSM, or None when it is off.

        The persistent stack publishes four parameters under
        ``regional_persistent_ssm_parameter_prefix(project_name)`` in this
        Region. Each is read as an ``AWS::SSM::Parameter::Value<String>``
        template parameter, which CloudFormation resolves on every deploy, so
        this stack needs the persistent stack deployed first: ``app.py`` makes
        it a dependency, and ``gco stacks deploy-all`` deploys it with the
        global stacks.
        """
        if not self.config.get_regional_persistent_bucket_config()["enabled"]:
            return None
        prefix = regional_persistent_ssm_parameter_prefix(self.config.get_project_name())

        def read(suffix: str) -> str:
            value: str = ssm.StringParameter.value_for_string_parameter(self, f"{prefix}/{suffix}")
            return value

        return PersistentBucketIdentity(
            name=read("name"),
            arn=read("arn"),
            region=read("region"),
            kms_key_arn=read("kms-key-arn"),
        )

    def _grant_persistent_bucket_to_job_role(self, persistent: PersistentBucketIdentity) -> None:
        """Attach RW on the persistent bucket and use of its key to the job-pod role.

        The same actions as the regional-shared grant, on the exact bucket ARN
        and key ARN the persistent stack published, so ``gco-service-account``
        can stage outputs there and read them back after an upgrade.
        """
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        self.service_account_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "s3:GetObject",
                    "s3:PutObject",
                    "s3:DeleteObject",
                    "s3:ListBucket",
                    "s3:GetBucketLocation",
                ],
                resources=[persistent.arn, f"{persistent.arn}/*"],
            )
        )
        self.service_account_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "kms:Decrypt",
                    "kms:Encrypt",
                    "kms:GenerateDataKey",
                    "kms:DescribeKey",
                ],
                resources=[persistent.kms_key_arn],
            )
        )
        acknowledge_nag_findings(
            self.service_account_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The persistent bucket RW grant uses an <arn>/* object-key wildcard on "
                        "the one bucket ARN this Region's persistent stack published in SSM; the "
                        "wildcard covers the object keys of that single bucket."
                    ),
                    "appliesTo": [f"Resource::<{self._template_parameter_id(persistent.arn)}>/*"],
                },
            ],
        )

    def _template_parameter_id(self, token: str) -> str:
        """The logical ID of the template parameter a ``value_for_string_parameter`` token names.

        cdk-nag renders a ``{"Ref": <id>}`` resource as ``<id>``, so an
        acknowledgment of a grant on that resource names the same ID.
        """
        resolved = self.resolve(token)
        if not (isinstance(resolved, dict) and isinstance(resolved.get("Ref"), str)):
            raise ValueError(f"expected a template parameter reference, got {resolved!r}")
        return str(resolved["Ref"])
