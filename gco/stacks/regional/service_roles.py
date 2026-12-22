"""The IAM roles the regional cluster's Kubernetes service accounts assume.

The job and model pod role, one role per platform service (inference monitor,
manifest processor, inference proxy, health monitor and, with cost monitoring,
cost monitor), the AWS Load Balancer Controller and KEDA operator roles, and
the EKS Pod Identity associations that offer the same roles to the pods. Also
the X-Ray span-export grant on the traced services' roles and the cost-monitor
role's lookup of the cost report bucket.
"""

from __future__ import annotations

from typing import Any

from aws_cdk import aws_eks as eks_l1  # L1 constructs (CfnPodIdentityAssociation)
from aws_cdk import aws_iam as iam

from gco.stacks.aws_load_balancer_controller_policy import (
    aws_load_balancer_controller_policy_document,
)
from gco.stacks.constants import api_gateway_auth_secret_name
from gco.stacks.regional.base import RegionalStackBase

#: IAM actions the traced API services use to export spans. The X-Ray OTLP
#: endpoint authorizes ``xray:PutSpans``; ``xray:PutTraceSegments`` covers the
#: segment API. X-Ray supports no resource-level scoping for either, so the
#: grant is ``Resource: *`` and write-only.
_TRACING_EXPORT_ACTIONS = ("xray:PutTraceSegments", "xray:PutSpans")


#: Part of the AwsSolutions-IAM5 ``Resource::*`` reason of every traced
#: service role while tracing is enabled. cdk-nag records one reason per
#: finding id and construct (the first acknowledgment wins), so a role that
#: already acknowledges ``Resource::*`` gets this appended to that reason
#: instead of a second acknowledgment the report would never show.
_TRACING_EXPORT_NAG_REASON = (
    "Tracing span export uses xray:PutTraceSegments and xray:PutSpans, which "
    "X-Ray grants only on Resource:* (no resource-level permissions); that "
    "statement is write-only and carries no other action."
)


#: DynamoDB actions the inference monitor's role holds on the inference
#: endpoints table: the API calls behind the ``InferenceEndpointStore`` methods
#: ``gco/services/inference_monitor.py`` invokes (``list_endpoints`` scans,
#: ``get_endpoint`` reads, the lifecycle/state/status writers are conditional
#: updates and ``delete_endpoint`` is the final conditional delete). Endpoint
#: creation is the CLI's (operator credentials), so there is no PutItem.
#: tests/test_inference_monitor_role.py pins this tuple to those call sites.
INFERENCE_MONITOR_TABLE_ACTIONS = (
    "dynamodb:DeleteItem",
    "dynamodb:GetItem",
    "dynamodb:Scan",
    "dynamodb:UpdateItem",
)


class ServiceRolesMixin(RegionalStackBase):
    """The service-account roles, their Pod Identity associations and their grants."""

    def _create_service_account_role(self) -> None:
        """Create IAM role for Kubernetes service account using EKS Pod Identity.

        Pod Identity is the recommended mechanism for EKS Auto Mode. It's simpler
        and more reliable than IRSA — no OIDC provider, no webhook injection, no
        projected tokens. EKS manages the credential injection automatically.

        The general workload role is deliberately separate from the manifest
        processor role. Job and inference workload service accounts must never
        receive queue-table mutation privileges; only the platform API/worker
        identity can claim, fence, or transition centralized queue records.

        The inference monitor has its own role for the same reason: it writes
        the inference endpoints table, and every job and model pod runs as
        ``gco-service-account``, so a shared role would let any of them
        rewrite endpoint desired state.
        """
        # User job and model pods: gco-service-account exists only in these
        # two namespaces (01-serviceaccounts.yaml).
        self.service_account_role = RegionalStackBase._create_irsa_role(
            self,
            "ServiceAccountRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["gco-service-account"],
            namespaces=["gco-jobs", "gco-inference"],
        )

        self.inference_monitor_role = RegionalStackBase._create_irsa_role(
            self,
            "InferenceMonitorRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["gco-inference-monitor-sa"],
            namespaces=["gco-system"],
        )

        self.manifest_processor_role = RegionalStackBase._create_irsa_role(
            self,
            "ManifestProcessorRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["gco-manifest-processor-sa"],
            namespaces=["gco-system"],
        )

        self.inference_proxy_role = RegionalStackBase._create_irsa_role(
            self,
            "InferenceProxyRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["gco-inference-proxy-sa"],
            namespaces=["gco-system"],
        )

        self.health_monitor_role = RegionalStackBase._create_irsa_role(
            self,
            "HealthMonitorRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["gco-health-monitor-sa"],
            namespaces=["gco-system"],
        )

        if self._cost_monitoring_active():
            self.cost_monitor_role = RegionalStackBase._create_irsa_role(
                self,
                "CostMonitorRole",
                oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
                oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
                service_account_names=["gco-cost-monitor-sa"],
                namespaces=["gco-system"],
            )
            self._grant_cost_report_bucket_discovery_to_cost_monitor()

        self._create_aws_load_balancer_controller_role()

        # OpenTelemetry span export (cdk.json ``tracing``): each traced API
        # service signs its own OTLP requests with its own role. The returned
        # note extends each role's existing IAM5 reason below.
        tracing_nag_note = self._grant_tracing_export_to_service_roles()

        # Grant permission to read the auth secret.
        #
        # The resource is built from the secret's name, the API Gateway Region
        # (where the API Gateway stack creates it) and this stack's account,
        # never from ``self.auth_secret_arn``. That is a cross-stack reference
        # (``api_gateway_stack.secret.secret_arn``) and renders differently by
        # topology: in another Region, an ARN built from the name without the
        # random suffix; in the same Region, a native export
        # (``<project>-api-gateway:ExportsOutputRefGCOAuthSecret<hash>``).
        # Issue #125 was a grant built on the export.
        #
        # ``-??????`` matches the six random characters Secrets Manager appends
        # to the name in the ARN, and nothing else. IAM evaluates the request
        # against that full ARN whether the caller names the secret by full ARN
        # or, as pods outside the API Gateway Region do, by the suffix-less one.
        # A trailing ``*`` would also have matched any other secret whose name
        # starts the same way, and cost an AwsSolutions-IAM5 acknowledgment.
        auth_secret_resource = (
            f"arn:{self.partition}:secretsmanager:{self.config.get_api_gateway_region()}"
            f":{self.account}:secret:"
            f"{api_gateway_auth_secret_name(self.config.get_project_name())}-??????"
        )
        self.manifest_processor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "secretsmanager:GetSecretValue",
                    "secretsmanager:DescribeSecret",
                ],
                resources=[auth_secret_resource],
            )
        )
        self.inference_proxy_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "secretsmanager:GetSecretValue",
                    "secretsmanager:DescribeSecret",
                ],
                resources=[auth_secret_resource],
            )
        )
        self.health_monitor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "secretsmanager:GetSecretValue",
                    "secretsmanager:DescribeSecret",
                ],
                resources=[auth_secret_resource],
            )
        )

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        # The SQS queue processor runs as gco-manifest-processor-sa. Keep
        # queue consumption on that dedicated platform identity; KEDA has its
        # own read-only queue role and general workload identities must not be
        # able to receive or delete submitted jobs.
        self.manifest_processor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "sqs:ReceiveMessage",
                    "sqs:DeleteMessage",
                ],
                resources=[self.job_queue.queue_arn],
            )
        )

        # Manifest API/worker metrics are emitted only by the dedicated
        # platform identity, never by user workload service accounts.
        self.manifest_processor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["cloudwatch:PutMetricData"],
                resources=["*"],
                conditions={"StringEquals": {"cloudwatch:namespace": "GCO/ManifestProcessor"}},
            )
        )

        # The central queue worker's spot price gate reads current spot
        # pricing before dispatching price-capped jobs.
        # ec2:DescribeSpotPriceHistory is a read-only Describe* action that
        # does not support resource-level scoping (Resource must be *).
        self.manifest_processor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ec2:DescribeSpotPriceHistory"],
                resources=["*"],
            )
        )

        # Add DynamoDB permissions for templates, webhooks, and job queue
        # Tables are created in the global stack and accessed from all regions
        project_name = self.config.get_project_name()
        global_region = self.config.get_global_region()

        # Health-monitor runtime grants are isolated from the shared workload
        # role. It can read/repair one endpoint-registry parameter, read webhook
        # subscriptions, publish only its metric namespace, and read the auth
        # secret granted above.
        self.health_monitor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:GetParameter", "ssm:PutParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{global_region}:{self.account}:"
                    f"parameter/{project_name}/alb-hostname-{self.deployment_region}"
                ],
            )
        )
        self.health_monitor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:Query", "dynamodb:Scan"],
                resources=[
                    f"arn:{self.partition}:dynamodb:{global_region}:{self.account}:"
                    f"table/{project_name}-webhooks",
                    f"arn:{self.partition}:dynamodb:{global_region}:{self.account}:"
                    f"table/{project_name}-webhooks/index/namespace-index",
                ],
            )
        )
        self.health_monitor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["cloudwatch:PutMetricData"],
                resources=["*"],
                conditions={"StringEquals": {"cloudwatch:namespace": "GCO/HealthMonitor"}},
            )
        )
        acknowledge_nag_findings(
            self.health_monitor_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "HealthMonitorRole has two unavoidable wildcard shapes: the "
                        "Secrets Manager random ARN suffix and cloudwatch:PutMetricData's "
                        "required Resource:*. PutMetricData is constrained to the exact "
                        "GCO/HealthMonitor namespace; all SSM and DynamoDB resources are exact."
                        + tracing_nag_note
                    ),
                    "appliesTo": ["Resource::*"],
                }
            ],
        )

        # The manifest processor is the only identity that can mutate the
        # centralized queue. Workload identities receive no access to the jobs
        # table, preventing submitted pods from forging queue state.
        manifest_table_prefix = (
            f"arn:{self.partition}:dynamodb:{global_region}:{self.account}:table/{project_name}"
        )
        self.manifest_processor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "dynamodb:GetItem",
                    "dynamodb:PutItem",
                    "dynamodb:UpdateItem",
                    "dynamodb:DeleteItem",
                    "dynamodb:Query",
                    "dynamodb:Scan",
                ],
                resources=[
                    f"{manifest_table_prefix}-job-templates",
                    f"{manifest_table_prefix}-job-templates/index/*",
                    f"{manifest_table_prefix}-webhooks",
                    f"{manifest_table_prefix}-webhooks/index/*",
                ],
            )
        )
        self.manifest_processor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "dynamodb:GetItem",
                    "dynamodb:PutItem",
                    "dynamodb:UpdateItem",
                    "dynamodb:Query",
                    "dynamodb:Scan",
                ],
                resources=[
                    f"{manifest_table_prefix}-jobs",
                    f"{manifest_table_prefix}-jobs/index/*",
                ],
            )
        )

        # The inference proxy needs only point reads of endpoint state. It has
        # no write, scan, index, S3, Kubernetes, or queue permissions.
        self.inference_proxy_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:GetItem"],
                resources=[f"{manifest_table_prefix}-inference-endpoints"],
            )
        )
        acknowledge_nag_findings(
            self.inference_proxy_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "InferenceProxyRole uses one wildcard only for the random "
                        "Secrets Manager ARN suffix. DynamoDB access is an exact-table "
                        "GetItem grant, and the role has no Kubernetes, queue, or write access."
                        + tracing_nag_note
                    ),
                    "appliesTo": ["Resource::*"],
                }
            ],
        )

        # The inference monitor reconciles endpoint desired state. These are
        # exactly the calls its InferenceEndpointStore methods make (scan the
        # table, read one record, conditional updates and the final delete);
        # creation belongs to the CLI, and the table has no secondary index.
        self.inference_monitor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=list(INFERENCE_MONITOR_TABLE_ACTIONS),
                resources=[f"{manifest_table_prefix}-inference-endpoints"],
            )
        )
        acknowledge_nag_findings(
            self.manifest_processor_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "ManifestProcessorRole has only four required wildcard shapes: "
                        "DynamoDB secondary indexes, the Secrets Manager generated ARN "
                        "suffix, cloudwatch:PutMetricData Resource:*, and the read-only "
                        "ec2:DescribeSpotPriceHistory Resource:* (Describe* actions do "
                        "not support resource-level scoping; the central queue worker's "
                        "spot price gate needs current pricing). DynamoDB table names "
                        "and the CloudWatch namespace are otherwise exact." + tracing_nag_note
                    ),
                    "appliesTo": ["Resource::*"],
                }
            ],
        )

        # Workload pods must run as gco-service-account to write artifacts
        # (it is the only identity with RW on the regional shared bucket plus
        # KMS encrypt), and without this statement that same role could not
        # publish training metrics — CloudWatch denied PutMetricData with a
        # warning most trainers swallow. Grant exactly one namespace,
        # configurable via cdk.json::workload_metrics.cloudwatch_namespace so
        # a deployment can point its own consumers at it; the default is a
        # GCO-owned workload namespace. PutMetricData does not support
        # resource-level scoping (Resource must be *), so the namespace
        # condition carries the whole restriction — the same shape as every
        # platform role's metrics grant.
        workload_metrics_config = self.node.try_get_context("workload_metrics") or {}
        workload_metrics_namespace = str(
            workload_metrics_config.get("cloudwatch_namespace") or "GCO/Workloads"
        )
        self.service_account_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["cloudwatch:PutMetricData"],
                resources=["*"],
                conditions={"StringEquals": {"cloudwatch:namespace": workload_metrics_namespace}},
            )
        )
        acknowledge_nag_findings(
            self.service_account_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The workload role has three Resource:* statements. "
                        "cloudwatch:PutMetricData does not support resource-level "
                        "scoping; it is constrained by a StringEquals condition to "
                        "exactly one configured workload metric namespace, matching "
                        "the namespace-conditioned metrics grants on the platform "
                        "roles. The two KMS statements cover the cluster-shared and "
                        "model weights buckets, whose keys live in the global stack "
                        "and are not exported: each is limited by kms:ViaService to "
                        "S3 in the bucket's region and by kms:EncryptionContext:aws:s3:arn "
                        "to that one bucket."
                    ),
                    "appliesTo": ["Resource::*"],
                }
            ],
        )

        # Vector-store read path for workloads (opt-in feature). Deliberately
        # LOCAL-region ARNs: the store is a DynamoDB global table with a
        # replica in this cluster's region, so pods query locally instead of
        # crossing regions to the primary. Every resource is exact — the
        # table and index names are deterministic from config — and the
        # grant is read-only: writes belong to the ingest Lambda in the
        # global stack, so a compromised workload cannot poison the corpus.
        # The embedding-model grant lets pods embed their own query text
        # with the exact model the corpus was ingested with.
        if self.config.get_vector_store_enabled():
            vector_store_table_prefix = (
                f"arn:{self.partition}:dynamodb:{self.region}:{self.account}:"
                f"table/{project_name}-vector-store"
            )
            self.service_account_role.add_to_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "dynamodb:SearchVectors",
                        "dynamodb:GetItem",
                        "dynamodb:Query",
                    ],
                    resources=[
                        vector_store_table_prefix,
                        f"{vector_store_table_prefix}/index/corpus-embedding-index",
                    ],
                )
            )
            self.service_account_role.add_to_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=["bedrock:InvokeModel"],
                    resources=[
                        f"arn:{self.partition}:bedrock:{self.region}::foundation-model/"
                        f"{self.config.get_vector_store_config()['embedding_model_id']}"
                    ],
                )
            )

        # S3 access is granted per bucket, never by name prefix: the model
        # weights bucket (read, _grant_model_bucket_read_to_job_role), the
        # cluster-shared bucket and this region's regional-shared bucket (read
        # and write). Those are the buckets docs/ and examples/ point jobs and
        # model pods at; every other <project>-* bucket (access logs, cost
        # reports, the analytics Studio bucket) is out of the pods' reach.

        # Create KEDA operator IAM role for SQS access
        self._create_keda_operator_role()

        # Create Pod Identity Associations for all service accounts
        self._create_pod_identity_associations()

    def _grant_tracing_export_to_service_roles(self) -> str:
        """Let the four traced API services export spans to X-Ray.

        Adds one write-only ``xray:PutTraceSegments`` / ``xray:PutSpans``
        statement to the health-monitor, manifest-processor, inference-proxy
        and (when cost monitoring deploys) cost-monitor roles — the roles
        their Deployments assume through the ``*_ROLE_ARN`` placeholders.
        Nothing is granted while ``tracing.enabled`` is false.

        Returns the sentence the callers append to the roles' existing
        AwsSolutions-IAM5 ``Resource::*`` reasons (empty when tracing is
        off). The cost-monitor role has no other wildcard, so it gets its own
        acknowledgment here.
        """
        if not self._tracing_config()["enabled"]:
            return ""

        roles = [self.health_monitor_role, self.manifest_processor_role, self.inference_proxy_role]
        if self._cost_monitoring_active():
            roles.append(self.cost_monitor_role)
        for role in roles:
            role.add_to_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=list(_TRACING_EXPORT_ACTIONS),
                    resources=["*"],
                )
            )

        if self._cost_monitoring_active():
            from gco.stacks.nag_suppressions import acknowledge_nag_findings

            acknowledge_nag_findings(
                self.cost_monitor_role,
                [
                    {
                        "id": "AwsSolutions-IAM5",
                        "reason": (
                            "CostMonitorRole's only wildcard is tracing. "
                            + _TRACING_EXPORT_NAG_REASON
                        ),
                        "appliesTo": ["Resource::*"],
                    }
                ],
            )
        return " " + _TRACING_EXPORT_NAG_REASON

    def _create_aws_load_balancer_controller_role(self) -> None:
        """Create the controller's exact OIDC-only IRSA role and v3.8.0 policy."""
        self.aws_load_balancer_controller_role = RegionalStackBase._create_irsa_role(
            self,
            "AwsLoadBalancerControllerRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["aws-load-balancer-controller"],
            namespaces=["kube-system"],
            include_pod_identity=False,
        )
        self.aws_load_balancer_controller_policy = iam.Policy(
            self,
            "AwsLoadBalancerControllerPolicy",
            document=iam.PolicyDocument.from_json(
                aws_load_balancer_controller_policy_document(self.partition)
            ),
        )
        self.aws_load_balancer_controller_role.attach_inline_policy(
            self.aws_load_balancer_controller_policy
        )

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            self.aws_load_balancer_controller_policy,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "This is the exact upstream AWS Load Balancer Controller v3.8.0 "
                        "IAM policy. Its Resource::* entries cover AWS APIs that cannot "
                        "be resource-scoped, while its wildcard ARN segments are limited "
                        "to the controller's supported EC2 and ELB resource types and "
                        "constrained by upstream cluster ownership tag conditions, and "
                        "its one Secrets Manager statement allows only CreateSecret on "
                        "the elasticloadbalancing-nlb* secrets a Network Load Balancer "
                        "creates for QUIC connection ID encryption. The role trust is "
                        "restricted to kube-system/aws-load-balancer-controller."
                    ),
                    "appliesTo": [
                        "Resource::*",
                        "Resource::arn:<AWS::Partition>:ec2:*:*:security-group/*",
                        (
                            "Resource::arn:<AWS::Partition>:elasticloadbalancing:*:*:"
                            "loadbalancer/app/*/*"
                        ),
                        (
                            "Resource::arn:<AWS::Partition>:elasticloadbalancing:*:*:"
                            "loadbalancer/net/*/*"
                        ),
                        ("Resource::arn:<AWS::Partition>:elasticloadbalancing:*:*:targetgroup/*/*"),
                        (
                            "Resource::arn:<AWS::Partition>:elasticloadbalancing:*:*:"
                            "listener-rule/app/*/*/*"
                        ),
                        (
                            "Resource::arn:<AWS::Partition>:elasticloadbalancing:*:*:"
                            "listener-rule/net/*/*/*"
                        ),
                        (
                            "Resource::arn:<AWS::Partition>:elasticloadbalancing:*:*:"
                            "listener/app/*/*/*"
                        ),
                        (
                            "Resource::arn:<AWS::Partition>:elasticloadbalancing:*:*:"
                            "listener/net/*/*/*"
                        ),
                        (
                            "Resource::arn:<AWS::Partition>:secretsmanager:*:*:"
                            "secret:elasticloadbalancing-nlb*"
                        ),
                    ],
                }
            ],
        )

    def _create_keda_operator_role(self) -> None:
        """Create IAM role for KEDA operator service account using EKS Pod Identity.

        This role allows the KEDA operator to access SQS queues for scaling
        based on queue depth. The role is assumed by the keda-operator service
        account in the keda namespace.
        """
        # Create IAM role with IRSA (OIDC) trust + Pod Identity trust
        self.keda_operator_role = RegionalStackBase._create_irsa_role(
            self,
            "KedaOperatorRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["keda-operator"],
            namespaces=["keda"],
        )

        # Add SQS permissions for KEDA to read queue metrics
        self.keda_operator_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "sqs:GetQueueAttributes",
                    "sqs:GetQueueUrl",
                ],
                resources=[
                    self.job_queue.queue_arn,
                    self.job_dlq.queue_arn,
                ],
            )
        )

        # CloudWatch read permissions for GPU-based autoscaling. The KEDA
        # aws-cloudwatch scaler reads ContainerInsights GPU utilization metrics
        # to scale inference roles that request GPUs — GPU is not a native HPA
        # resource metric, so this is the only path that can drive GPU scaling.
        # The CloudWatch read APIs do not support resource-level IAM scoping, so
        # they are granted account-wide (read-only).
        self.keda_operator_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "cloudwatch:GetMetricData",
                    "cloudwatch:GetMetricStatistics",
                    "cloudwatch:ListMetrics",
                ],
                resources=["*"],
            )
        )

        # cdk-nag suppression: the CloudWatch metric-read APIs do not support
        # resource-level IAM scoping — Resource: * is the only valid form.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            self.keda_operator_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The KEDA operator reads CloudWatch metrics "
                        "(GetMetricData, GetMetricStatistics, ListMetrics) to "
                        "drive GPU-based autoscaling. These APIs do not support "
                        "resource-level IAM scoping — Resource: * is the only "
                        "valid form. The grant is read-only."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )

    def _create_pod_identity_associations(self) -> None:
        """Create EKS Pod Identity Associations for all service accounts.

        Pod Identity is the recommended mechanism for EKS Auto Mode. Each
        association links an IAM role to a Kubernetes service account in a
        specific namespace. EKS manages credential injection automatically.

        Stores associations in self._pod_identity_associations so the
        kubectl-applier custom resource can declare an explicit dependency,
        ensuring credentials are available before workloads start.
        """
        self._pod_identity_associations: list[Any] = []

        # Health monitor — isolated write access for ALB hostname self-healing.
        health_assoc = eks_l1.CfnPodIdentityAssociation(
            self,
            "PodIdentity-health-monitor",
            cluster_name=self.cluster.cluster_name,
            namespace="gco-system",
            service_account="gco-health-monitor-sa",
            role_arn=self.health_monitor_role.role_arn,
        )
        self._pod_identity_associations.append(health_assoc)

        # Manifest API and central queue worker — dedicated queue mutation role.
        manifest_assoc = eks_l1.CfnPodIdentityAssociation(
            self,
            "PodIdentity-manifest-processor",
            cluster_name=self.cluster.cluster_name,
            namespace="gco-system",
            service_account="gco-manifest-processor-sa",
            role_arn=self.manifest_processor_role.role_arn,
        )
        self._pod_identity_associations.append(manifest_assoc)

        # Inference data plane — exact secret + endpoint-table read role, with
        # no Kubernetes RBAC binding.
        inference_proxy_assoc = eks_l1.CfnPodIdentityAssociation(
            self,
            "PodIdentity-inference-proxy",
            cluster_name=self.cluster.cluster_name,
            namespace="gco-system",
            service_account="gco-inference-proxy-sa",
            role_arn=self.inference_proxy_role.role_arn,
        )
        self._pod_identity_associations.append(inference_proxy_assoc)

        # Inference monitor — reconciles endpoints with its own role (endpoint
        # table writes), which no job or model pod can assume.
        inference_monitor_assoc = eks_l1.CfnPodIdentityAssociation(
            self,
            "PodIdentity-inference-monitor",
            cluster_name=self.cluster.cluster_name,
            namespace="gco-system",
            service_account="gco-inference-monitor-sa",
            role_arn=self.inference_monitor_role.role_arn,
        )
        self._pod_identity_associations.append(inference_monitor_assoc)

        # Cost monitor — only when the pipeline deploys here (the role and
        # 34-cost-monitor.yaml are gated the same way).
        if self._cost_monitoring_active():
            cost_monitor_assoc = eks_l1.CfnPodIdentityAssociation(
                self,
                "PodIdentity-cost-monitor",
                cluster_name=self.cluster.cluster_name,
                namespace="gco-system",
                service_account="gco-cost-monitor-sa",
                role_arn=self.cost_monitor_role.role_arn,
            )
            self._pod_identity_associations.append(cost_monitor_assoc)

        # Shared GCO service account for user job and inference workloads —
        # the two namespaces 01-serviceaccounts.yaml actually declares it in.
        # (A gco-system association used to be created as well; no such
        # ServiceAccount exists there, so it never bound anything.)
        for namespace in ["gco-jobs", "gco-inference"]:
            assoc = eks_l1.CfnPodIdentityAssociation(
                self,
                f"PodIdentity-gco-sa-{namespace}",
                cluster_name=self.cluster.cluster_name,
                namespace=namespace,
                service_account="gco-service-account",
                role_arn=self.service_account_role.role_arn,
            )
            self._pod_identity_associations.append(assoc)

        # KEDA operator — needs SQS access for queue-based scaling
        keda_assoc = eks_l1.CfnPodIdentityAssociation(
            self,
            "PodIdentity-keda-operator",
            cluster_name=self.cluster.cluster_name,
            namespace="keda",
            service_account="keda-operator",
            role_arn=self.keda_operator_role.role_arn,
        )
        self._pod_identity_associations.append(keda_assoc)

        # EFS CSI driver — needs EFS access for shared storage
        efs_assoc = eks_l1.CfnPodIdentityAssociation(
            self,
            "PodIdentity-efs-csi",
            cluster_name=self.cluster.cluster_name,
            namespace="kube-system",
            service_account="efs-csi-controller-sa",
            role_arn=self.efs_csi_role.role_arn,
        )
        self._pod_identity_associations.append(efs_assoc)

        # CloudWatch agent — needs CloudWatch access for observability
        cw_assoc = eks_l1.CfnPodIdentityAssociation(
            self,
            "PodIdentity-cloudwatch",
            cluster_name=self.cluster.cluster_name,
            namespace="amazon-cloudwatch",
            service_account="cloudwatch-agent",
            role_arn=self.cloudwatch_role.role_arn,
        )
        self._pod_identity_associations.append(cw_assoc)

        # FSx CSI driver — only when FSx is enabled (created later in _create_fsx_lustre)
        # The FSx Pod Identity association is added in _create_fsx_lustre instead

    def _grant_cost_report_bucket_discovery_to_cost_monitor(self) -> None:
        """Let the cost-monitor role resolve the cost report bucket it writes to.

        The bucket lives in ``GCOMonitoringStack`` in the monitoring region,
        which deploys *after* every regional stack, and it carries a
        CloudFormation-generated physical name — S3 bucket names are a global
        namespace and a deleted name is not reliably reusable, so nothing
        reconstructs it from project/account/region any more. That inverts
        the old grant direction:

        1. The monitoring stack publishes the bucket's identity at
           ``<cost_report_ssm_parameter_prefix>/{name,arn,region}`` and grants
           every regional cost-monitor role S3 object/bucket actions through
           the bucket policy and KMS use through the key policy — principal
           based, so this stack never needs the bucket or key ARN.
        2. This stack grants the role exactly one permission:
           ``ssm:GetParameter`` on the ``/name`` parameter, by literal ARN. The
           service reads it at runtime (``COST_REPORT_BUCKET_PARAMETER`` /
           ``COST_REPORT_BUCKET_PARAMETER_REGION`` in ``34-cost-monitor.yaml``).

        On a fresh ``deploy-all`` the parameter appears only once monitoring is
        deployed; the service re-resolves on every scheduled pass, so the
        pipeline self-heals without ordering hacks. No wildcard remains on the
        role, so no cdk-nag acknowledgement is needed here.
        """
        monitoring_region = self.config.get_monitoring_region()
        parameter_name = self._cost_report_bucket_parameter_name()
        self.cost_monitor_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:GetParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{monitoring_region}:{self.account}:"
                    f"parameter{parameter_name}"
                ],
            )
        )
