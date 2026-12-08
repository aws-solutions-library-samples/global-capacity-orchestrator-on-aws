"""The kubectl-applier Lambda and the trigger of the cluster convergence pipeline.

``_apply_kubernetes_manifests`` renders every ``{{PLACEHOLDER}}`` replacement
of the manifests in ``lambda/kubectl-applier-simple/manifests/`` and creates
``HelmInstallCharts``, the custom resource that starts the convergence state
machine (``helm_installer.py``): base manifests, Helm charts, post-Helm
manifests, then the Gateway ALB's publication. The pure helpers here compute
groups of those replacements, and ``_deployment_timestamp`` the synth-time
token that makes every deployment converge again.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import aws_cdk.aws_eks_v2 as eks
from aws_cdk import CustomResource, Duration
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_

from gco.argocd_config import compute_argocd_replacements
from gco.config.config_loader import DEFAULT_RECORD_RETENTION_DAYS
from gco.eks_capabilities_config import (
    compute_eks_capabilities_replacements,
    kro_kubernetes_username,
)
from gco.gateway_health_check_config import compute_gateway_health_check_replacements
from gco.hyperpod_config import compute_hyperpod_replacements
from gco.inference_proxy_config import (
    compute_inference_proxy_tls_replacements as _compute_inference_proxy_tls_replacements,
)
from gco.keep_warm import compute_keep_warm_replacements
from gco.manifest_security_policy import validate_manifest_security_policy
from gco.pcs_config import compute_pcs_replacements
from gco.resource_governance import kueue_efa_quota, parse_k8s_quantity, validated_resource_quota
from gco.slurm_config import compute_slurm_replacements
from gco.stacks.constants import (
    DEFAULT_MANIFEST_RESOURCE_CAPS,
    LAMBDA_PYTHON_RUNTIME,
    MOONCAKE_MASTER_DEFAULT_IMAGE,
)
from gco.stacks.regional.base import RegionalStackBase
from gco.stacks.regional.buckets import (
    _compute_kubectl_cluster_shared_replacements,
    _compute_kubectl_regional_persistent_replacements,
    _compute_kubectl_regional_shared_replacements,
)
from gco.stacks.regional.helm_values import (
    _HELM_OVERRIDE_CONTEXT_KEY,
    _helm_chart_enabled,
    _parse_helm_enabled_overrides,
)

#: Kept importable under its old name; the merge and its checks live in
#: gco/resource_governance.py, which ConfigLoader shares.
_validated_resource_quota = validated_resource_quota


#: (per-manifest cap, container ceiling, namespace ceiling) triples for the
#: cross-layer invariant: container_max_* <= *_per_manifest <= max_*.
_MANIFEST_CAP_INVARIANTS = (
    ("max_cpu_per_manifest", "container_max_cpu", "max_cpu"),
    ("max_memory_per_manifest", "container_max_memory", "max_memory"),
    ("max_gpu_per_manifest", "container_max_gpu", "max_gpu"),
)


def _validated_manifest_caps(raw: object, resource_quota: dict[str, str]) -> dict[str, str]:
    """Merge ``job_validation_policy.resource_quotas`` over defaults; validate.

    Three layers govern job resources and must tell one story: the
    manifest/queue processors cap what a single submitted manifest may total
    (these values), the LimitRange (CPU, memory) and the GPU cap admission
    policy cap each container, and the namespace ResourceQuota caps the
    aggregate. Enforce
    ``container_max_* <= *_per_manifest <= max_*`` at synth so the front door
    never rejects a manifest whose pods the namespace would admit and never
    accepts one that can never run — previously the defaults disagreed
    (per-manifest 4 GPUs vs the platform's own 16-GPU EFA training example).

    Raises:
        ValueError: On unknown keys, unparseable quantities, or a violated
            layering invariant.
    """
    if not isinstance(raw, dict):
        raise ValueError(
            "cdk.json context 'job_validation_policy.resource_quotas' must be an "
            f"object, got {type(raw).__name__}"
        )
    unknown = sorted(set(raw) - set(DEFAULT_MANIFEST_RESOURCE_CAPS))
    if unknown:
        allowed = ", ".join(sorted(DEFAULT_MANIFEST_RESOURCE_CAPS))
        raise ValueError(
            "cdk.json context 'job_validation_policy.resource_quotas' has unknown "
            f"key(s) {unknown}; allowed: {allowed}"
        )
    merged = {
        key: str(raw.get(key, default)) for key, default in DEFAULT_MANIFEST_RESOURCE_CAPS.items()
    }
    parsed: dict[str, float] = {}
    for key, value in merged.items():
        try:
            parsed[key] = parse_k8s_quantity(value)
        except ValueError as exc:
            raise ValueError(
                f"job_validation_policy.resource_quotas.{key}={value!r} is not a "
                "valid Kubernetes quantity"
            ) from exc
    for manifest_key, container_key, namespace_key in _MANIFEST_CAP_INVARIANTS:
        container_value = parse_k8s_quantity(resource_quota[container_key])
        namespace_value = parse_k8s_quantity(resource_quota[namespace_key])
        if parsed[manifest_key] < container_value:
            raise ValueError(
                f"job_validation_policy.resource_quotas.{manifest_key}="
                f"{merged[manifest_key]!r} is below resource_quota.{container_key}="
                f"{resource_quota[container_key]!r}: the front door would reject a "
                "manifest whose single container the per-container ceiling admits"
            )
        if parsed[manifest_key] > namespace_value:
            raise ValueError(
                f"job_validation_policy.resource_quotas.{manifest_key}="
                f"{merged[manifest_key]!r} exceeds resource_quota.{namespace_key}="
                f"{resource_quota[namespace_key]!r}: the front door would accept a "
                "manifest the namespace ResourceQuota can never admit"
            )
    return merged


def _compute_kubectl_scheduler_replacements(
    *, kueue_enabled: bool, slurm_enabled: bool, kubeflow_trainer_enabled: bool = False
) -> dict[str, str]:
    """Build the kubectl-applier replacements that gate scheduler manifests.

    When Kueue is enabled the ``{{KUEUE_ENABLED}}`` gate resolves so the
    default queue topology (post-helm-kueue-default-queues.yaml) applies;
    when Slurm is enabled the ``{{SLURM_ENABLED}}`` gate resolves so the
    Slinky NetworkPolicies (post-helm-slurm-network.yaml) apply; when the
    Kubeflow Trainer is enabled the ``{{KUBEFLOW_TRAINER_ENABLED}}`` gate
    resolves so the built-in ClusterTrainingRuntime blueprints
    (post-helm-kubeflow-trainer-runtimes.yaml) apply. A disabled
    scheduler leaves its placeholder unreplaced, the applier skips the file,
    and _FEATURE_RESOURCE_INVENTORY prunes previously applied objects — the
    same optional-feature gating observability, FSx, and Valkey use.
    """
    replacements: dict[str, str] = {}
    if kueue_enabled:
        replacements["{{KUEUE_ENABLED}}"] = "true"
    if slurm_enabled:
        replacements["{{SLURM_ENABLED}}"] = "true"
    if kubeflow_trainer_enabled:
        replacements["{{KUBEFLOW_TRAINER_ENABLED}}"] = "true"
    return replacements


def _compute_kubectl_observability_replacements(
    enabled: bool, *, grafana_admin_password_rotation_schedule: str = ""
) -> dict[str, str]:
    """Build the kubectl-applier replacements that gate the observability manifests.

    Pure helper kept at module scope so presence/absence can be asserted
    without synthesizing a full regional stack. When observability is enabled
    the ``{{CLUSTER_OBSERVABILITY_ENABLED}}`` gate resolves to ``"true"`` so the
    gp3 StorageClass, ServiceMonitors, dashboards, and credential-rotation
    CronJob render and apply, and ``{{GRAFANA_ADMIN_PASSWORD_ROTATION_SCHEDULE}}``
    resolves to the configured cron. When disabled the dict is empty, so those
    manifests keep an unreplaced ``{{...}}`` token and the applier skips them —
    the same optional-feature gating FSx and Valkey already rely on.
    """
    if not enabled:
        return {}
    return {
        "{{CLUSTER_OBSERVABILITY_ENABLED}}": "true",
        "{{GRAFANA_ADMIN_PASSWORD_ROTATION_SCHEDULE}}": grafana_admin_password_rotation_schedule,
    }


def _decimal_string(value: float) -> str:
    """Render a float as a plain decimal (``1e-05`` -> ``"0.00001"``).

    ``repr`` is the shortest string that round-trips the float, and
    formatting its ``Decimal`` with ``"f"`` removes any exponent, so the
    services' ``float()`` parse sees exactly the configured value.
    """
    return format(Decimal(repr(float(value))), "f")


def _compute_kubectl_tracing_replacements(tracing: Mapping[str, Any]) -> dict[str, str]:
    """Build the ``{{TRACING_*}}`` kubectl-applier replacements.

    Unlike the feature gates above, both keys are ALWAYS emitted: they sit
    in the four core API Deployments (health-monitor, manifest-processor,
    inference-proxy, cost-monitor), and a placeholder left unreplaced makes
    the applier skip the whole file. Tracing off therefore renders
    ``GCO_TRACING_ENABLED: "false"`` rather than withholding the key.
    """
    return {
        "{{TRACING_ENABLED}}": "true" if tracing["enabled"] else "false",
        "{{TRACING_SAMPLE_RATIO}}": _decimal_string(tracing["sample_ratio"]),
    }


def _trusted_registries_base(job_policy: Mapping[str, Any]) -> list[str]:
    """The operator's ``trusted_registries``, or the services' defaults when unset.

    The stack adds the project's ECR registries before it renders the list,
    so the rendered value is never empty and the services' own
    empty-means-default fallback never applies. A policy without the key
    therefore starts from the same defaults the services use
    (``gco.job_admission.DEFAULT_TRUSTED_REGISTRIES``) rather than from an
    empty list that would leave only ECR trusted. A list the operator wrote,
    an empty one included, is kept as written.
    """
    from gco.job_admission import DEFAULT_TRUSTED_REGISTRIES

    configured = job_policy.get("trusted_registries")
    if configured is None:
        return list(DEFAULT_TRUSTED_REGISTRIES)
    return list(configured)


def _augment_trusted_registries_with_project_ecr(
    base: list[str],
    *,
    account: str,
    regions: list[str],
    global_region: str,
    url_suffix: str,
) -> list[str]:
    """Return the configured trusted registries plus the project's own ECR.

    The new ``gco images build`` flow pushes images to a per-account ECR
    registry under ``<account>.dkr.ecr.<region>.<url-suffix>/gco/<name>``.
    Without this augmentation the queue/manifest validators would treat
    those URIs as untrusted and reject every job that uses one — which
    defeats the whole point of the image registry feature.

    Returns the unique union of the operator-configured ``base`` list
    plus the per-region project ECR hostnames (one per deployed region,
    plus the global region where ``gco-global`` provisions the source
    repo). Order is stable so the rendered ConfigMap doesn't churn
    between deploys.
    """
    augmented: list[str] = list(base)
    seen = set(augmented)
    targets = list(dict.fromkeys([global_region, *regions]))
    if account:
        for region in targets:
            host = f"{account}.dkr.ecr.{region}.{url_suffix}"
            if host not in seen:
                augmented.append(host)
                seen.add(host)
    return augmented


def _deployment_timestamp() -> str:
    """Return the synth-time token that deliberately retriggers convergence."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class KubernetesManifestsMixin(RegionalStackBase):
    """The kubectl-applier Lambda, the manifest replacements and the convergence trigger."""

    def _create_kubectl_lambda(self) -> None:
        """Create Lambda function to apply Kubernetes manifests using Python client.

        Note: This creates the Lambda and provider but does NOT create the custom resource.
        The custom resource is created in _apply_kubernetes_manifests() after ALB is created,
        so that target group ARNs can be passed to the manifests.
        """
        project_name = self.config.get_project_name()

        # Create IAM role for kubectl Lambda
        kubectl_lambda_role = iam.Role(
            self,
            "KubectlLambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaVPCAccessExecutionRole"
                ),
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                ),
            ],
        )

        # The handler's only EKS call is DescribeCluster (endpoint and CA for
        # its kubeconfig); it authenticates to Kubernetes with a presigned
        # sts:GetCallerIdentity URL, which needs no IAM permission, and its
        # Kubernetes rights come from the access entry below. It assumes no
        # other role.
        kubectl_lambda_role.add_to_policy(
            iam.PolicyStatement(
                actions=["eks:DescribeCluster"],
                resources=[self.cluster.cluster_arn],
            )
        )

        # Allow the convergence apply tasks to record per-phase status to SSM
        # (base-manifests / post-helm-manifests), mirroring the helm worker, so
        # `gco stacks addons status` surfaces the apply passes alongside charts.
        kubectl_lambda_role.add_to_policy(
            iam.PolicyStatement(
                actions=["ssm:PutParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{self.deployment_region}:{self.account}:"
                    f"parameter/{project_name}/addons/*"
                ],
            )
        )

        # Create security group for kubectl Lambda
        kubectl_lambda_sg = ec2.SecurityGroup(
            self,
            "KubectlLambdaSG",
            vpc=self.vpc,
            description="Security group for kubectl Lambda to access EKS cluster",
            security_group_name=f"{self.config.get_project_name()}-kubectl-lambda-sg-{self.deployment_region}",
            allow_all_outbound=True,  # Lambda needs outbound access to EKS API
        )

        # Allow Lambda security group to access EKS cluster security group on port 443
        # The EKS cluster security group is automatically created by EKS
        self.cluster.cluster_security_group.add_ingress_rule(
            peer=kubectl_lambda_sg,
            connection=ec2.Port.tcp(443),
            description="Allow kubectl Lambda to access EKS API",
        )

        # Create Lambda function (Python-only, no Docker!)
        # Store function name as string attribute for cross-stack references
        # This avoids CDK cross-environment resolution issues when account is unresolved
        self.kubectl_lambda_function_name = f"{project_name}-kubectl-{self.deployment_region}"
        self.kubectl_lambda = lambda_.Function(
            self,
            "KubectlApplierFunction",
            function_name=self.kubectl_lambda_function_name,
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset("lambda/kubectl-applier-simple-build"),
            timeout=Duration.minutes(15),  # Max Lambda timeout
            memory_size=512,
            role=kubectl_lambda_role,
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            security_groups=[kubectl_lambda_sg],  # Use the security group we created
            environment={
                "CLUSTER_NAME": self.cluster.cluster_name,
                "REGION": self.deployment_region,
                # Lets the convergence apply tasks record per-phase status to
                # SSM (/<project>/addons/<region>/{base,post-helm}-manifests).
                "PROJECT_NAME": project_name,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )

        # Add EKS access entry for the Lambda role to authenticate with the cluster
        # This grants the Lambda role cluster admin permissions
        self.kubectl_lambda_access_entry = eks.AccessEntry(
            self,
            "KubectlLambdaAccessEntry",
            cluster=self.cluster,  # type: ignore[arg-type]
            principal=kubectl_lambda_role.role_arn,
            access_policies=[
                eks.AccessPolicy.from_access_policy_name(
                    "AmazonEKSClusterAdminPolicy", access_scope_type=eks.AccessScopeType.CLUSTER
                )
            ],
        )

        # No custom-resource provider needed: the kubectl-applier Lambda is now
        # invoked directly by the convergence state machine (the base and
        # post-Helm apply tasks), not through a CloudFormation custom resource.

        # cdk-nag: the role's only Resource:* statement is the X-Ray
        # write grant CDK adds for active tracing. Kubernetes access comes
        # from the EKS access entry above, not from IAM.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            kubectl_lambda_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The only Resource:* statement is xray:PutTraceSegments and "
                        "xray:PutTelemetryRecords, which CDK adds for active Lambda "
                        "tracing and X-Ray grants only on Resource:*. EKS access is "
                        "DescribeCluster on this cluster's ARN, SSM writes are limited "
                        "to /<project>/addons/*, and the Kubernetes permissions come "
                        "from the cluster access entry rather than IAM."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )

    def _apply_kubernetes_manifests(self) -> None:
        """Build the complete base/Helm/post-Helm convergence pipeline.

        This is called after the Gateway certificate and shared storage exist.
        The post-Helm pass creates the internal ALB through Gateway API only
        after the mandatory AWS Load Balancer Controller is installed.
        """

        # Build image replacements dict
        # Include one deployment token to force pod rollouts and bind live
        # validation to this exact asynchronous convergence execution.
        deployment_timestamp = _deployment_timestamp()
        self.addon_deployment_token = deployment_timestamp

        # Get resource thresholds from config
        thresholds = self.config.get_resource_thresholds()

        # Get manifest processor resource quotas.
        # Resource quotas and the security/image policy now live under the
        # shared job_validation_policy section because both the REST
        # manifest_processor and the SQS queue_processor read them. Service-
        # specific knobs (replicas, validation_enabled, max_request_body_bytes,
        # etc.) stay under manifest_processor. Inference TLS proxy CPU and HPA
        # settings live in their own optional block.
        mp_config = self.config.get_manifest_processor_config()
        inference_proxy_config = self.config.get_inference_proxy_config()
        job_policy = self.node.try_get_context("job_validation_policy") or {}
        job_quotas = _validated_manifest_caps(
            job_policy.get("resource_quotas", {}),
            _validated_resource_quota(self.node.try_get_context("resource_quota") or {}),
        )
        allowed_kinds = job_policy.get(
            "allowed_kinds",
            # Fallback mirrors manifest_processor.DEFAULT_ALLOWED_KINDS (kept
            # inline so CDK synth never imports service modules; lockstep is
            # pinned by tests/test_manifest_processor_extended.py::TestAllowedKindsLockstep).
            [
                "Job",
                "CronJob",
                "Deployment",
                "StatefulSet",
                "DaemonSet",
                "Service",
                "ConfigMap",
                "Pod",
                "TrainJob",
            ],
        )

        security_policy = validate_manifest_security_policy(
            job_policy.get("manifest_security_policy", {})
        )

        def _policy_str(value: object) -> str:
            if type(value) is not bool:
                raise ValueError("job validation policy values must be booleans")
            return "true" if value else "false"

        require_accelerator_toleration = _policy_str(
            job_policy.get("require_accelerator_toleration", True)
        )
        validation_enabled = _policy_str(mp_config.get("validation_enabled", True))

        image_replacements = {
            "{{BACKEND_TLS_CERTIFICATE_ARN}}": self.backend_tls_certificate_arn,
            "{{HEALTH_MONITOR_IMAGE}}": self.health_monitor_image.image_uri,
            "{{MANIFEST_PROCESSOR_IMAGE}}": self.manifest_processor_image.image_uri,
            "{{INFERENCE_PROXY_IMAGE}}": self.inference_proxy_image.image_uri,
            "{{INFERENCE_MONITOR_IMAGE}}": self.inference_monitor_image.image_uri,
            # External, pinned upstream image for the shared Mooncake master
            # (bundles the mooncake_master binary). Same default as disaggregated
            # role pods; per-endpoint spec.mooncake.store.master_image overrides.
            "{{MOONCAKE_MASTER_IMAGE}}": MOONCAKE_MASTER_DEFAULT_IMAGE,
            "{{CLUSTER_NAME}}": self.cluster.cluster_name,
            "{{REGION}}": self.deployment_region,
            "{{AUTH_SECRET_ARN}}": self.auth_secret_arn,
            "{{SERVICE_ACCOUNT_ROLE_ARN}}": self.service_account_role.role_arn,
            "{{INFERENCE_MONITOR_ROLE_ARN}}": self.inference_monitor_role.role_arn,
            "{{MANIFEST_PROCESSOR_ROLE_ARN}}": self.manifest_processor_role.role_arn,
            "{{INFERENCE_PROXY_ROLE_ARN}}": self.inference_proxy_role.role_arn,
            "{{HEALTH_MONITOR_ROLE_ARN}}": self.health_monitor_role.role_arn,
            "{{EFS_FILE_SYSTEM_ID}}": self.efs_file_system.file_system_id,
            "{{JOB_QUEUE_URL}}": self.job_queue.queue_url,
            "{{DEPLOYMENT_TIMESTAMP}}": deployment_timestamp,
            # Resource thresholds
            "{{CPU_THRESHOLD}}": str(thresholds.cpu_threshold),
            "{{MEMORY_THRESHOLD}}": str(thresholds.memory_threshold),
            "{{GPU_THRESHOLD}}": str(thresholds.gpu_threshold),
            "{{PENDING_PODS_THRESHOLD}}": str(thresholds.pending_pods_threshold),
            "{{PENDING_REQUESTED_CPU_VCPUS}}": str(thresholds.pending_requested_cpu_vcpus),
            "{{PENDING_REQUESTED_MEMORY_GB}}": str(thresholds.pending_requested_memory_gb),
            "{{PENDING_REQUESTED_GPUS}}": str(thresholds.pending_requested_gpus),
            # Deployment prefix (#139). Injected so in-cluster services (the
            # inference monitor) resolve project-scoped SSM paths
            # (/<project>/regional-shared-bucket/*) instead of a hardcoded
            # /gco/ namespace, letting two deployments share an account+region.
            "{{PROJECT_NAME}}": self.config.get_project_name(),
            # DynamoDB table names (from global stack)
            "{{TEMPLATES_TABLE_NAME}}": f"{self.config.get_project_name()}-job-templates",
            "{{WEBHOOKS_TABLE_NAME}}": f"{self.config.get_project_name()}-webhooks",
            "{{JOBS_TABLE_NAME}}": f"{self.config.get_project_name()}-jobs",
            "{{INFERENCE_ENDPOINTS_TABLE_NAME}}": (
                f"{self.config.get_project_name()}-inference-endpoints"
            ),
            # DynamoDB region (global stack region, may differ from cluster region)
            "{{DYNAMODB_REGION}}": self.config.get_global_region(),
            # Global region for cross-region SSM reads/writes (e.g. the health
            # monitor's /<project>/alb-hostname-<region> sync in the global region).
            "{{GLOBAL_REGION}}": self.config.get_global_region(),
            # Manifest processor resource quotas (sourced from shared policy).
            "{{MP_MAX_CPU_PER_MANIFEST}}": job_quotas["max_cpu_per_manifest"],
            "{{MP_MAX_MEMORY_PER_MANIFEST}}": job_quotas["max_memory_per_manifest"],
            "{{MP_MAX_GPU_PER_MANIFEST}}": job_quotas["max_gpu_per_manifest"],
            # Require accelerator (GPU/Neuron/EFA) jobs to carry a matching
            # toleration (shared policy). Mirrored on the SQS path via
            # {{QP_REQUIRE_ACCELERATOR_TOLERATION}} so neither path is a bypass.
            "{{MP_REQUIRE_ACCELERATOR_TOLERATION}}": require_accelerator_toleration,
            # Manifest processor namespace allowlist (sourced from shared policy).
            # Both the REST manifest processor and the SQS queue processor
            # read from job_validation_policy.allowed_namespaces so a single
            # edit takes effect on both submission paths at the next deploy.
            "{{MP_ALLOWED_NAMESPACES}}": ",".join(
                job_policy.get("allowed_namespaces", ["gco-jobs"])
            ),
            # Manifest processor Kubernetes resource kind allowlist (shared policy).
            "{{MP_ALLOWED_KINDS}}": ",".join(allowed_kinds),
            # Manifest processor image registry allowlist (sourced from shared
            # policy). Augmented with the project's own ECR registry hostnames
            # so jobs built via ``gco images build`` aren't rejected by the
            # REST submission path. Identical augmentation runs on the SQS
            # path below — see ``{{QP_TRUSTED_REGISTRIES}}``.
            "{{MP_TRUSTED_REGISTRIES}}": ",".join(
                _augment_trusted_registries_with_project_ecr(
                    _trusted_registries_base(job_policy),
                    account=self.account,
                    regions=self.config.get_regions(),
                    global_region=self.config.get_global_region(),
                    url_suffix=self.url_suffix,
                )
            ),
            "{{MP_TRUSTED_DOCKERHUB_ORGS}}": ",".join(job_policy.get("trusted_dockerhub_orgs", [])),
            # Manifest parsing and pod-security policy use the same values as
            # the queue processor, preventing REST/SQS validation drift.
            "{{MP_VALIDATION_ENABLED}}": validation_enabled,
            "{{MP_YAML_MAX_DEPTH}}": str(mp_config.get("yaml_max_depth", 50)),
            "{{MP_BLOCK_PRIVILEGED}}": _policy_str(security_policy["block_privileged"]),
            "{{MP_BLOCK_PRIVILEGE_ESCALATION}}": _policy_str(
                security_policy["block_privilege_escalation"]
            ),
            "{{MP_BLOCK_HOST_NETWORK}}": _policy_str(security_policy["block_host_network"]),
            "{{MP_BLOCK_HOST_PID}}": _policy_str(security_policy["block_host_pid"]),
            "{{MP_BLOCK_HOST_IPC}}": _policy_str(security_policy["block_host_ipc"]),
            "{{MP_BLOCK_HOST_PATH}}": _policy_str(security_policy["block_host_path"]),
            "{{MP_BLOCK_ADDED_CAPABILITIES}}": _policy_str(
                security_policy["block_added_capabilities"]
            ),
            "{{MP_BLOCK_RUN_AS_ROOT}}": _policy_str(security_policy["block_run_as_root"]),
            # Manifest processor request body size cap (HTTP 413 middleware).
            # Lives at cdk.json::manifest_processor.max_request_body_bytes.
            "{{MP_MAX_REQUEST_BODY_BYTES}}": str(
                mp_config.get("max_request_body_bytes", 1_048_576)
            ),
            # Inference request bodies use the same operator-configured cap,
            # but retain a service-specific placeholder for future tuning.
            "{{INFERENCE_PROXY_MAX_REQUEST_BODY_BYTES}}": str(
                mp_config.get("max_request_body_bytes", 1_048_576)
            ),
            # Shared pure renderer keeps production and Kind typed values in
            # lockstep (Quantity string for request, YAML integers for the HPA
            # target and the min/max replica bounds).
            **_compute_inference_proxy_tls_replacements(inference_proxy_config),
            # Platform ALB target-group health check (post-helm-gateway.yaml),
            # bare YAML integers from cdk.json gateway_health_check. Always
            # emitted: the Gateway file must never be skipped.
            **compute_gateway_health_check_replacements(self._gateway_health_check_config()),
            # The keep-warm GPU pool's consolidateAfter (47-nodepool-gpu-keep-warm.yaml)
            # and the health monitor's copy of it, from cdk.json gpu_keep_warm.
            **compute_keep_warm_replacements(self._gpu_keep_warm_config()),
            # Manifest-processor sizing is an operator decision made in
            # cdk.json (validated in ConfigLoader): the fixed replica count and
            # the application container's limits render verbatim. The optional
            # CPU HPA (35-manifest-processor-hpa.yaml) is gated by
            # {{MP_HPA_ENABLED}} below; when it is on, the Deployment carries
            # gco.aws/hpa-controls-replicas="true" so the applier stops
            # re-asserting replicas and the HPA's scale value survives.
            "{{MP_REPLICAS}}": str(mp_config["replicas"]),
            "{{MP_CPU_LIMIT}}": str(mp_config["resource_limits"]["cpu"]),
            "{{MP_MEMORY_LIMIT}}": str(mp_config["resource_limits"]["memory"]),
            "{{MP_HPA_CONTROLS_REPLICAS}}": (
                "true" if mp_config["autoscaling"]["enabled"] else "false"
            ),
            # Regional worker for the DynamoDB-backed global queue. Multiple API
            # replicas are safe because JobStore claims are conditional and
            # lease-backed; each replica also reconciles K8s status transitions.
            "{{CENTRAL_QUEUE_WORKER_ENABLED}}": (
                "true" if mp_config.get("central_queue_worker_enabled", True) else "false"
            ),
            "{{CENTRAL_QUEUE_POLL_INTERVAL_SECONDS}}": str(
                mp_config.get("central_queue_poll_interval_seconds", 10)
            ),
            "{{CENTRAL_QUEUE_BATCH_SIZE}}": str(mp_config.get("central_queue_batch_size", 5)),
            "{{CENTRAL_QUEUE_RECONCILE_LIMIT}}": str(
                mp_config.get("central_queue_reconcile_limit", 100)
            ),
            "{{CENTRAL_QUEUE_LEASE_SECONDS}}": str(
                mp_config.get("central_queue_lease_seconds", 300)
            ),
            "{{CENTRAL_QUEUE_LEASE_RENEWAL_SECONDS}}": str(
                mp_config.get("central_queue_lease_renewal_seconds", 60)
            ),
            # Days a finished central queue record stays before DynamoDB's TTL
            # deletes it. Every writer of finished records reads it: the
            # manifest processor (queue API and worker) and the SQS consumer.
            "{{CENTRAL_QUEUE_RECORD_RETENTION_DAYS}}": str(
                mp_config.get("central_queue_record_retention_days", DEFAULT_RECORD_RETENTION_DAYS)
            ),
            "{{QUEUE_TARGET_REGIONS}}": ",".join(self.config.get_regions()),
        }

        # Always-on Cluster_Shared_Bucket replacements. Populated from the
        # SharedBucketIdentity resolved in __init__ via cross-region SSM
        # read from GCOGlobalStack. Never gated on the analytics toggle —
        # the gco-cluster-shared-bucket ConfigMap is applied to every
        # regional cluster.
        image_replacements.update(
            _compute_kubectl_cluster_shared_replacements(self.cluster_shared_identity)
        )

        # Always-on Regional_Shared_Bucket replacements. Read straight off the
        # local constructs created by _create_regional_shared_bucket (which
        # runs earlier in __init__, before _apply_kubernetes_manifests), so no
        # SSM round-trip is needed — unlike the cluster-shared bucket, this one
        # is owned by this stack. Never gated on a toggle: the bucket is
        # unconditional, so the gco-regional-shared-bucket ConfigMap is applied
        # to every regional cluster.
        image_replacements.update(
            _compute_kubectl_regional_shared_replacements(
                name=self.regional_shared_bucket.bucket_name,
                arn=self.regional_shared_bucket.bucket_arn,
                region=self.deployment_region,
            )
        )
        image_replacements.update(
            _compute_kubectl_regional_persistent_replacements(self.persistent_bucket_identity)
        )

        # Opt-in Local Zones (cdk.json local_zones): each zone's NodeClass and
        # CPU and GPU NodePools render into 48-nodepool-local-zones.yaml. A
        # Region without a zone leaves the placeholder unreplaced, so the
        # applier skips the file; each zone's drain resource removes its
        # objects when the zone goes (gco/stacks/regional/local_zones.py).
        image_replacements.update(self._local_zone_manifest_replacements())

        # OpenTelemetry tracing of the API services (on by default). Both
        # placeholders are always substituted — "false" when tracing is off —
        # because they sit in the core service Deployments, and a leftover
        # placeholder would make the applier skip the whole file.
        image_replacements.update(_compute_kubectl_tracing_replacements(self._tracing_config()))

        # Cluster observability (on by default): gate the gp3 StorageClass and
        # the ServiceMonitors/dashboards on the toggle. When enabled the gating
        # placeholders resolve so those manifests apply; when disabled the keys
        # are absent, so the manifests keep an unreplaced placeholder and the
        # applier skips them (same mechanism FSx/Valkey use).
        _obs_config = self.config.get_cluster_observability_config()
        image_replacements.update(
            _compute_kubectl_observability_replacements(
                bool(_obs_config["enabled"]),
                grafana_admin_password_rotation_schedule=str(
                    _obs_config["grafana"]["admin_password_rotation_schedule"]
                ),
            )
        )
        # Scheduler gates: resolve through the same enablement helper that
        # selects the Helm charts, so the default Kueue queue topology and the
        # Slinky Slurm NetworkPolicies apply exactly when their scheduler does.
        _helm_config = self.node.try_get_context("helm") or {}
        _helm_overrides = _parse_helm_enabled_overrides(
            self.node.try_get_context(_HELM_OVERRIDE_CONTEXT_KEY)
        )
        image_replacements.update(
            _compute_kubectl_scheduler_replacements(
                kueue_enabled=_helm_chart_enabled(_helm_config, _helm_overrides, "kueue"),
                slurm_enabled=_helm_chart_enabled(_helm_config, _helm_overrides, "slurm"),
                kubeflow_trainer_enabled=_helm_chart_enabled(
                    _helm_config, _helm_overrides, "kubeflow_trainer"
                ),
            )
        )
        # Self-managed platform add-ons: the same enablement helper selects the
        # charts, so the post-Helm Argo CD fence / root Application and the
        # Crossplane function + RBAC apply exactly when their chart does.
        image_replacements.update(
            compute_argocd_replacements(
                self._argocd_config(),
                enabled=_helm_chart_enabled(_helm_config, _helm_overrides, "argocd"),
                region=self.deployment_region,
                # The configured (literal) cluster name renders the GitOps
                # path placeholders; a token would turn the path into a
                # deploy-time join for no gain.
                cluster_name=self.cluster_config.cluster_name,
            )
        )
        if _helm_chart_enabled(_helm_config, _helm_overrides, "crossplane"):
            image_replacements["{{CROSSPLANE_ENABLED}}"] = "true"
        # Slurm: the accounting database, its backup CronJob and the cluster
        # identity render only while the Slinky charts install (the same
        # enablement that resolves {{SLURM_ENABLED}} above).
        _slurm_enabled = _helm_chart_enabled(_helm_config, _helm_overrides, "slurm")
        image_replacements.update(
            compute_slurm_replacements(self._slurm_config(), enabled=_slurm_enabled)
        )
        # AWS PCS: the API pod's backend list (both Slurm backends), the
        # cluster id, identity and default queue (always emitted), plus the
        # gate and CIDR for post-helm-pcs-network.yaml while PCS is on. The
        # cluster id is a deploy-time token in managed mode.
        image_replacements.update(
            compute_pcs_replacements(
                self._pcs_config(),
                enabled=self.pcs is not None,
                slinky_enabled=_slurm_enabled,
                cluster_id=self.pcs.cluster_id if self.pcs is not None else "",
                vpc_cidr=self.vpc.vpc_cidr_block,
                controller_address=self.pcs.controller_address if self.pcs is not None else "",
            )
        )

        # SageMaker HyperPod: the gate, the Region's health-monitoring agent
        # image and the Kueue quotas for the HyperPod queue, emitted only while
        # HyperPod is on (the manifests stay gated out and are pruned otherwise).
        image_replacements.update(
            compute_hyperpod_replacements(
                self._hyperpod_config(),
                enabled=self._hyperpod_active(),
                region=self.deployment_region,
            )
        )

        # Cost monitoring (on by default): gate the cost-monitor Deployment
        # and the Grafana cost dashboard on the toggle via the same
        # unreplaced-placeholder mechanism. The image/role placeholders exist
        # only when the pipeline is active, so a disabled deployment leaves
        # 34-cost-monitor.yaml and the cost dashboard unapplied.
        if self._cost_monitoring_active():
            _cost_config = self.config.get_cost_monitoring_config()
            image_replacements.update(
                {
                    "{{COST_MONITORING_ENABLED}}": "true",
                    "{{COST_MONITOR_IMAGE}}": self.cost_monitor_image.image_uri,
                    "{{COST_MONITOR_ROLE_ARN}}": self.cost_monitor_role.role_arn,
                    # The bucket's CloudFormation-generated name is published by
                    # the monitoring stack (deployed after this one); the service
                    # resolves it from SSM at runtime instead of receiving a
                    # reconstructed name here.
                    "{{COST_REPORT_BUCKET_PARAMETER}}": self._cost_report_bucket_parameter_name(),
                    "{{COST_REPORT_BUCKET_PARAMETER_REGION}}": self.config.get_monitoring_region(),
                    "{{COST_REPORT_INTERVAL_MINUTES}}": str(
                        _cost_config["reports"]["interval_minutes"]
                    ),
                }
            )

        # Optional manifest-processor CPU autoscaler. When disabled the key is
        # absent, 35-manifest-processor-hpa.yaml keeps an unreplaced placeholder,
        # the applier skips it and prunes any HPA a previous deploy created.
        if mp_config["autoscaling"]["enabled"]:
            image_replacements.update(
                {
                    "{{MP_HPA_ENABLED}}": "true",
                    "{{MP_HPA_MAX_REPLICAS}}": str(mp_config["autoscaling"]["max_replicas"]),
                    "{{MP_HPA_CPU_TARGET_UTILIZATION}}": str(
                        mp_config["autoscaling"]["cpu_target_utilization_percentage"]
                    ),
                }
            )

        # MLflow (on by default, requires observability): gate the server and
        # client NetworkPolicies (post-helm-mlflow-network.yaml) and the HTTPS
        # front door with its trust bundle (post-helm-mlflow-tls.yaml) on the
        # toggle via the same unreplaced-placeholder mechanism; a disabled
        # deployment leaves the files unapplied and the applier prunes what
        # they created plus the chart-managed metadata claim helm uninstall
        # leaves behind (metadata is discarded, artifacts stay in S3).
        if self._mlflow_active():
            image_replacements.update({"{{MLFLOW_ENABLED}}": "true"})

        # Add queue processor replacements if enabled
        qp_config = self.node.try_get_context("queue_processor") or {}

        # In-VPC ranges job pods may reach on any port (03-network-policies.yaml
        # allow-vpc-egress) and the MLflow server admits probes from
        # (post-helm-mlflow-network.yaml). Generates a YAML block of ipBlock
        # entries from the vpc_endpoint_cidrs array. The placeholder
        # {{VPC_ENDPOINT_CIDR_BLOCKS}} sits at 8-space indentation in the
        # manifest, so the first entry needs no leading indent (the manifest
        # provides it) and subsequent entries are indented to align.
        vpc_endpoint_cidrs = self.node.try_get_context("vpc_endpoint_cidrs") or ["10.0.0.0/16"]
        cidr_lines = []
        for i, cidr in enumerate(vpc_endpoint_cidrs):
            prefix = "" if i == 0 else "        "
            cidr_lines.append(f'{prefix}- ipBlock:\n            cidr: "{cidr}"')
        image_replacements["{{VPC_ENDPOINT_CIDR_BLOCKS}}"] = "\n".join(cidr_lines)

        # NetworkPolicy enforcement on EKS Auto Mode is a ConfigMap-driven
        # switch (06-network-policy-controller.yaml); render the operator's
        # choice as the literal the controller reads.
        image_replacements["{{NETWORK_POLICY_ENFORCEMENT}}"] = (
            "true" if self._network_policy_enforcement() else "false"
        )

        # Resource governance for gco-jobs namespace: ResourceQuota caps aggregate
        # resource consumption across the namespace, the LimitRange caps
        # per-container CPU and memory, and the gco-jobs-container-gpu-limit
        # admission policy caps per-container GPUs (LIMIT_MAX_GPU is a CEL
        # integer literal there and the cap its annotation reports). Values
        # come from cdk.json `resource_quota` context merged
        # over gco.stacks.constants.DEFAULT_RESOURCE_QUOTA (per-container
        # maxima sized to one full accelerator-node slice) and validated at
        # synth: every value must parse as a Kubernetes quantity, the GPU cap
        # must be a whole number from 0 to 999, and the container maxima must
        # fit inside the namespace ceilings.
        resource_quota = _validated_resource_quota(
            self.node.try_get_context("resource_quota") or {}
        )
        image_replacements["{{QUOTA_MAX_CPU}}"] = resource_quota["max_cpu"]
        image_replacements["{{QUOTA_MAX_MEMORY}}"] = resource_quota["max_memory"]
        image_replacements["{{QUOTA_MAX_GPU}}"] = resource_quota["max_gpu"]
        image_replacements["{{QUOTA_MAX_EFA}}"] = kueue_efa_quota(resource_quota["max_gpu"])
        image_replacements["{{QUOTA_MAX_PODS}}"] = resource_quota["max_pods"]
        image_replacements["{{LIMIT_MAX_CPU}}"] = resource_quota["container_max_cpu"]
        image_replacements["{{LIMIT_MAX_MEMORY}}"] = resource_quota["container_max_memory"]
        image_replacements["{{LIMIT_MAX_GPU}}"] = resource_quota["container_max_gpu"]

        if self.queue_processor_enabled:
            image_replacements["{{QUEUE_PROCESSOR_IMAGE}}"] = self.queue_processor_image.image_uri
            image_replacements["{{QP_POLLING_INTERVAL}}"] = str(
                qp_config.get("polling_interval", 10)
            )
            image_replacements["{{QP_MAX_CONCURRENT_JOBS}}"] = str(
                qp_config.get("max_concurrent_jobs", 10)
            )
            image_replacements["{{QP_MESSAGES_PER_JOB}}"] = str(
                qp_config.get("messages_per_job", 1)
            )
            image_replacements["{{QP_SUCCESSFUL_JOBS_HISTORY}}"] = str(
                qp_config.get("successful_jobs_history", 20)
            )
            image_replacements["{{QP_FAILED_JOBS_HISTORY}}"] = str(
                qp_config.get("failed_jobs_history", 10)
            )
            image_replacements["{{QP_ALLOWED_NAMESPACES}}"] = ",".join(
                job_policy.get("allowed_namespaces", ["gco-jobs"])
            )
            image_replacements["{{QP_ALLOWED_KINDS}}"] = ",".join(allowed_kinds)
            # Resource caps, image allowlist, and security policy are shared
            # with the REST manifest processor. Source them from the
            # job_validation_policy section so a single change in cdk.json
            # takes effect on both submission paths at the next deploy.
            image_replacements["{{QP_MAX_GPU_PER_MANIFEST}}"] = job_quotas["max_gpu_per_manifest"]
            image_replacements["{{QP_MAX_CPU_PER_MANIFEST}}"] = job_quotas["max_cpu_per_manifest"]
            image_replacements["{{QP_MAX_MEMORY_PER_MANIFEST}}"] = job_quotas[
                "max_memory_per_manifest"
            ]
            image_replacements["{{QP_TRUSTED_REGISTRIES}}"] = ",".join(
                _augment_trusted_registries_with_project_ecr(
                    _trusted_registries_base(job_policy),
                    account=self.account,
                    regions=self.config.get_regions(),
                    global_region=self.config.get_global_region(),
                    url_suffix=self.url_suffix,
                )
            )
            image_replacements["{{QP_TRUSTED_DOCKERHUB_ORGS}}"] = ",".join(
                job_policy.get("trusted_dockerhub_orgs", [])
            )

            # Security policy toggles — shared with the REST manifest_processor.
            # Both services read the same cdk.json section so a single policy
            # flip (e.g. block_run_as_root: true) takes effect on both paths.
            image_replacements["{{QP_BLOCK_PRIVILEGED}}"] = _policy_str(
                security_policy["block_privileged"]
            )
            image_replacements["{{QP_BLOCK_PRIVILEGE_ESCALATION}}"] = _policy_str(
                security_policy["block_privilege_escalation"]
            )
            image_replacements["{{QP_BLOCK_HOST_NETWORK}}"] = _policy_str(
                security_policy["block_host_network"]
            )
            image_replacements["{{QP_BLOCK_HOST_PID}}"] = _policy_str(
                security_policy["block_host_pid"]
            )
            image_replacements["{{QP_BLOCK_HOST_IPC}}"] = _policy_str(
                security_policy["block_host_ipc"]
            )
            image_replacements["{{QP_BLOCK_HOST_PATH}}"] = _policy_str(
                security_policy["block_host_path"]
            )
            image_replacements["{{QP_BLOCK_ADDED_CAPABILITIES}}"] = _policy_str(
                security_policy["block_added_capabilities"]
            )
            image_replacements["{{QP_BLOCK_RUN_AS_ROOT}}"] = _policy_str(
                security_policy["block_run_as_root"]
            )
            # Require accelerator (GPU/Neuron/EFA) jobs to carry a matching
            # toleration — shared with the REST manifest_processor via
            # {{MP_REQUIRE_ACCELERATOR_TOLERATION}}.
            image_replacements["{{QP_REQUIRE_ACCELERATOR_TOLERATION}}"] = (
                require_accelerator_toleration
            )

        # Add Valkey endpoint if enabled
        if hasattr(self, "valkey_cache") and self.valkey_cache:
            image_replacements["{{VALKEY_ENDPOINT}}"] = self.valkey_cache.attr_endpoint_address
            image_replacements["{{VALKEY_PORT}}"] = self.valkey_cache.attr_endpoint_port

        # Add Aurora pgvector endpoint if enabled
        if hasattr(self, "aurora_cluster") and self.aurora_cluster:
            image_replacements["{{AURORA_PGVECTOR_ENDPOINT}}"] = (
                self.aurora_cluster.cluster_endpoint.hostname
            )
            image_replacements["{{AURORA_PGVECTOR_READER_ENDPOINT}}"] = (
                self.aurora_cluster.cluster_read_endpoint.hostname
            )
            image_replacements["{{AURORA_PGVECTOR_PORT}}"] = str(
                self.aurora_cluster.cluster_endpoint.port
            )
            image_replacements["{{AURORA_PGVECTOR_SECRET_ARN}}"] = self.aurora_secret.secret_arn

        # Add vector-store discovery if enabled. Every value is deterministic
        # at synth time (the global stack names the table and index from the
        # same config), so no cross-stack reference is needed; the manifest's
        # {{REGION}} key points pods at their cluster's LOCAL global-table
        # replica. When disabled, the placeholders stay unreplaced and the
        # applier skips 26-storage-vector-store.yaml entirely.
        if self.config.get_vector_store_enabled():
            vector_store_config = self.config.get_vector_store_config()
            image_replacements["{{VECTOR_STORE_TABLE_NAME}}"] = (
                f"{self.config.get_project_name()}-vector-store"
            )
            image_replacements["{{VECTOR_STORE_INDEX_NAME}}"] = "corpus-embedding-index"
            image_replacements["{{VECTOR_STORE_EMBEDDING_MODEL_ID}}"] = str(
                vector_store_config["embedding_model_id"]
            )
            image_replacements["{{VECTOR_STORE_DIMENSIONS}}"] = str(
                vector_store_config["dimensions"]
            )

        # Add FSx replacements if enabled
        if self.fsx_file_system:
            image_replacements["{{FSX_FILE_SYSTEM_ID}}"] = self.fsx_file_system.ref
            image_replacements["{{FSX_DNS_NAME}}"] = self.fsx_file_system.attr_dns_name
            image_replacements["{{FSX_MOUNT_NAME}}"] = self.fsx_file_system.attr_lustre_mount_name

        # kro capability tenant RBAC (07-kro-tenant-access.yaml). The token is
        # emitted only when kro is enabled for this region; a disabled
        # capability leaves it unreplaced so the applier skips the file and
        # prunes the registered inventory. The capability acts as the
        # assumed-role session <role>/KRO, which is the RBAC subject.
        kro_role = getattr(self, "eks_capability_roles", {}).get("kro")
        image_replacements.update(
            compute_eks_capabilities_replacements(
                kro_username=(
                    kro_kubernetes_username(
                        partition=self.partition,
                        account=self.account,
                        role_name=kro_role.role_name,
                    )
                    if kro_role is not None
                    else None
                )
            )
        )

        # ── Trigger the convergence pipeline (fire-and-forget) ───────────────
        # A single custom resource starts the HelmInstallStateMachine, which now
        # owns the WHOLE cluster convergence: apply base manifests -> install
        # Helm charts -> apply post-Helm (CRD-dependent) manifests -> publish
        # the Gateway-created ALB and optionally register it with Global
        # Accelerator. The resource returns
        # as soon as the execution is *started* (no isComplete waiter), so the
        # cluster's CloudFormation lifecycle is never bound to the multi-minute
        # add-on convergence — a slow chart can't blow CloudFormation's ~1h
        # custom-resource ceiling and roll back (destroy) the freshly-created
        # cluster. Status lives in SSM and is surfaced via `gco stacks addons
        # status`; re-converge out-of-band with `gco stacks addons install`.
        #
        # The execution input carries everything the state-machine tasks need:
        # chart selection/overrides, the manifest ImageReplacements (for the base
        # and post-Helm kubectl passes), the endpoint-registry identity, and the
        # optional Global Accelerator EndpointGroupArn.
        convergence_properties: dict[str, Any] = {
            "ClusterName": self.cluster.cluster_name,
            "Region": self.deployment_region,
            # Helm chart selection + per-chart value overrides (e.g. Volcano
            # image_registry redirected to the ECR mirror when enabled), the
            # overrides as one JSON string so their types survive CloudFormation.
            "EnabledCharts": self._get_enabled_helm_charts(),
            "Charts": self._helm_chart_value_overrides_json(),
            "KedaOperatorRoleArn": self.keda_operator_role.role_arn,
            # Template substitutions for the base + post-Helm kubectl passes.
            "ImageReplacements": image_replacements,
            # Project name lets the orchestrator persist the execution input
            # to SSM so `gco stacks addons install` can replay the whole
            # pipeline without reconstructing chart/manifest config.
            "ProjectName": self.config.get_project_name(),
            "RegistryRegion": self.config.get_global_region(),
            # Force re-invocation on every deployment (new charts.yaml,
            # manifest, or image) so convergence re-runs end to end.
            "DeploymentTimestamp": deployment_timestamp,
        }
        if self.global_accelerator_enabled:
            convergence_properties["EndpointGroupArn"] = self.endpoint_group_arn

        converge_trigger = CustomResource(
            self,
            "HelmInstallCharts",
            service_token=self.helm_installer_provider.service_token,
            properties=convergence_properties,
        )
        self.converge_trigger = converge_trigger
        converge_trigger.node.add_dependency(self.helm_installer_provider_log_group)
        converge_trigger.node.add_dependency(self.aws_load_balancer_controller_policy)

        # The trigger (and therefore the whole convergence pipeline) must run
        # after the cluster, shared storage, managed-addon IRSA patches, and Pod
        # Identity associations exist: the base manifests reference their tokens,
        # and the rollout-restarts at the end of the base pass need the patched
        # service accounts (otherwise the mutating webhook can't inject
        # AWS_ROLE_ARN and the controllers fail with "no EC2 IMDS role found" —
        # PVCs stuck Pending, missing Container Insights metrics; see the
        # UpdateEfsCsiAddonRole resource in _create_efs_csi_driver_addon). These
        # gates previously sat on the synchronous KubectlApplyManifests custom
        # resource; the base apply now lives in the state machine, so the gate
        # moves to the trigger.
        converge_trigger.node.add_dependency(self.cluster)
        converge_trigger.node.add_dependency(self.efs_file_system)
        if self.fsx_file_system:
            converge_trigger.node.add_dependency(self.fsx_file_system)
        # The API Deployment is rendered with the PCS cluster id, and its role
        # holds the grants the facts resource resolved; both must exist first.
        if self.pcs is not None:
            converge_trigger.node.add_dependency(self.pcs)
        for attr in (
            "_efs_csi_addon_role_update",
            "_fsx_csi_addon_role_update",
            "_cloudwatch_addon_role_update",
        ):
            update_cr = getattr(self, attr, None)
            if update_cr is not None:
                converge_trigger.node.add_dependency(update_cr)
        # The trigger also needs both EKS access entries before it starts the
        # asynchronous pipeline. Keeping these explicit is essential on delete:
        # the ordered Helm teardown runs while its Kubernetes authentication is
        # still valid, then the trigger/access entries/cluster can disappear.
        for attr in (
            "kubectl_lambda_access_entry",
            "helm_installer_access_entry",
            "ga_registration_access_entry",
        ):
            access_entry = getattr(self, attr, None)
            if access_entry is not None:
                converge_trigger.node.add_dependency(access_entry)
        for assoc in self._pod_identity_associations:
            converge_trigger.node.add_dependency(assoc)
        # The base pass rolls the inference monitor onto its own role; the
        # role's policy (a separate resource the ARN token does not order)
        # must exist before the new pods first reconcile.
        converge_trigger.node.add_dependency(self.inference_monitor_role)

        # Deletion must run in the opposite safety order: synchronous Helm
        # teardown first (quiescing endpoint writers and removing Gateway
        # resources), then the unconditional endpoint deregistration guard,
        # then the convergence trigger and its EKS access entries. Build the
        # create-time chain as trigger -> endpoint guard -> Helm teardown so
        # CloudFormation reverses it during stack deletion.
        helm_teardown = getattr(self, "helm_teardown_resource", None)
        ga_deregistration = getattr(self, "ga_deregistration_resource", None)
        if helm_teardown is not None:
            if ga_deregistration is not None:
                helm_teardown.node.add_dependency(ga_deregistration)
                ga_deregistration.node.add_dependency(converge_trigger)
            else:
                helm_teardown.node.add_dependency(converge_trigger)
        elif ga_deregistration is not None:
            ga_deregistration.node.add_dependency(converge_trigger)
