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

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar, cast

import aws_cdk.aws_eks_v2 as eks
import yaml
from aws_cdk import (
    Acknowledgment,
    Annotations,
    CfnElement,
    CfnJson,
    CfnOutput,
    CfnResource,
    CfnTag,
    CustomResource,
    Duration,
    Fn,
    RemovalPolicy,
    Stack,
    Token,
    Validations,
)
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_efs as efs
from aws_cdk import aws_eks as eks_l1  # L1 constructs (CfnPodIdentityAssociation)
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as events_targets
from aws_cdk import aws_fsx as fsx
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from aws_cdk import aws_ssm as ssm
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as sfn_tasks
from aws_cdk import custom_resources as cr
from constructs import Construct

from gco.argocd_config import (
    argocd_chart_values,
    compute_argocd_replacements,
    validate_argocd_config,
)
from gco.config.config_loader import (
    TRACING_CONTEXT_KEY,
    TRACING_OVERRIDES_CONTEXT_KEY,
    ConfigLoader,
    ConfigValidationError,
    parse_bool_flag,
    read_block_flag,
    resolve_tracing_config,
)
from gco.eks_capabilities_config import (
    CAPABILITY_TYPE_API_NAMES,
    compute_eks_capabilities_replacements,
    enabled_capability_types,
    kro_kubernetes_username,
    normalize_eks_capabilities_config,
)
from gco.fsx_lustre_config import default_per_unit_storage_throughput
from gco.gateway_health_check_config import (
    GATEWAY_HEALTH_CHECK_CONTEXT_KEY,
    compute_gateway_health_check_replacements,
    validate_gateway_health_check_config,
)
from gco.hyperpod_config import (
    compute_hyperpod_replacements,
    hyperpod_enabled,
    validate_hyperpod_config,
)
from gco.inference_proxy_config import (
    compute_inference_proxy_tls_replacements as _compute_inference_proxy_tls_replacements,
)
from gco.keep_warm import (
    KEEP_WARM_CONTEXT_KEY,
    KEEP_WARM_LABEL,
    compute_keep_warm_replacements,
    validate_keep_warm_config,
)
from gco.manifest_security_policy import validate_manifest_security_policy
from gco.pcs_config import compute_pcs_replacements, pcs_enabled, validate_pcs_config
from gco.resource_governance import kueue_efa_quota, validated_resource_quota
from gco.service_images import SERVICE_DOCKERFILE, discover_services, service_build_args
from gco.slurm_config import (
    SLURM_ACCOUNTING_BACKUP_PREFIX,
    SLURM_CLUSTER_CHART_NAME,
    accounting_in_cluster,
    compute_slurm_replacements,
    slurm_chart_values,
    validate_slurm_config,
)
from gco.stacks.aws_load_balancer_controller_policy import (
    aws_load_balancer_controller_policy_document,
)
from gco.stacks.constants import (
    AURORA_POSTGRES_VERSION,
    DEFAULT_MANIFEST_RESOURCE_CAPS,
    EKS_ADDON_CLOUDWATCH_OBSERVABILITY,
    EKS_ADDON_EFS_CSI_DRIVER,
    EKS_ADDON_FSX_CSI_DRIVER,
    EKS_ADDON_METRICS_SERVER,
    EKS_ADDON_POD_IDENTITY_AGENT,
    EKS_UNSUPPORTED_AZ_IDS,
    LAMBDA_PYTHON_RUNTIME,
    LIVE_VALIDATION_DISABLE_EFS_BACKUPS_CONTEXT,
    MOONCAKE_MASTER_DEFAULT_IMAGE,
    VALKEY_MAJOR_ENGINE_VERSION,
    api_gateway_auth_secret_name,
    backend_tls_certificate_arn_parameter_name,
    cluster_shared_ssm_parameter_prefix,
    cost_report_ssm_parameter_prefix,
    parse_k8s_quantity,
    regional_persistent_ssm_parameter_prefix,
    regional_shared_ssm_parameter_prefix,
    s3_bucket_kms_conditions,
)
from gco.stacks.hyperpod_cluster import HyperpodCluster
from gco.stacks.lambda_assets import lambda_source_code
from gco.stacks.pcs_cluster import PcsCluster

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Generated at (UTC): 2026-11-27T20:35:51Z
# Generated from Git commit: 6749b1664ca1bc124f3bebe6b36dfb3cd00ba0ef
# Flowchart(s) generated from this file:
#   * ``GCORegionalStack.__init__`` -> ``diagrams/code_diagrams/gco/stacks/regional_stack.GCORegionalStack___init__.html``
#     (PNG: ``diagrams/code_diagrams/gco/stacks/regional_stack.GCORegionalStack___init__.png``)
#   * ``GCORegionalStack._get_volcano_image_mirror_config`` -> ``diagrams/code_diagrams/gco/stacks/regional_stack.GCORegionalStack__get_volcano_image_mirror_config.html``
#     (PNG: ``diagrams/code_diagrams/gco/stacks/regional_stack.GCORegionalStack__get_volcano_image_mirror_config.png``)
# Regenerate with ``SOURCE_DATE_EPOCH=<unix-seconds> GCO_DIAGRAM_SOURCE_COMMIT=<40-char-sha> python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


_LIVE_VALIDATION_PROVIDER_LOG_CONTEXT = "gco_live_validation_retain_provider_log_groups"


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


#: StorageClass name for in-cluster observability PVCs (Prometheus, Grafana,
#: Alertmanager). The value overrides reference this name, and the gated gp3
#: StorageClass manifest (25-storage-observability-gp3.yaml) declares it. A
#: synth test asserts the two stay in lockstep. The manifest keeps this name
#: static (a placeholder in ``metadata.name`` would fail k8s schema
#: validation), so the toggle gate lives in an annotation value instead.
_OBSERVABILITY_STORAGE_CLASS = "gco-observability-gp3"

#: Node affinity for the memory-heavy observability singletons (Prometheus,
#: Grafana, MLflow): instances with more than 4 GiB, so 8 GiB or larger.
#: EKS Auto Mode's built-in general-purpose pool bin-packs by requests and
#: its smallest instances are 2 vCPU / 4 GiB. Three consecutive EKS 1.37
#: live validations showed those nodes cannot carry one of these pods next
#: to the ~1 GiB Bottlerocket host footprint (kubelet, containerd and one
#: shim per pod, CoreDNS, the network-policy and node-monitoring agents, the
#: EBS CSI node plugin) that the kubelet's 627Mi reservation under-counts:
#: the node reached ~95% memory, reclaim evicted the host daemons' text
#: pages (direct reclaim, ~1 GiB of active file pages churning, PSI memory
#: "full" above 30% over five minutes, ~4k major page faults/s with up to
#: 1.5 cores of kernel time on a 2-vCPU node), and every probe on the node
#: timed out: Grafana never became ready, Prometheus answered OpenCost with
#: 503s, and MLflow was liveness-killed in a loop. Resource requests alone
#: did not help, because Karpenter kept picking 4 GiB instances for them.
#: ``eks.amazonaws.com/instance-memory`` (MiB) is an Auto Mode well-known
#: label, so Karpenter provisions a matching instance from the same pool
#: and the kube-scheduler honors the same expression. Injected by the stack
#: (not charts.yaml) because the label exists only on EKS Auto Mode nodes;
#: the kind-based CI installs the same charts with the shipped values and
#: would otherwise never schedule them. A plain literal assignment (no
#: annotation) on purpose: the kind examples-smoke job lifts this module's
#: literal constants with ``ast.Assign`` + ``ast.literal_eval`` to run
#: ``_mlflow_chart_values`` outside CDK.
_LARGE_MEMORY_NODE_AFFINITY = {
    "nodeAffinity": {
        "requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [
                {
                    "matchExpressions": [
                        {
                            "key": "eks.amazonaws.com/instance-memory",
                            "operator": "Gt",
                            "values": ["4096"],
                        }
                    ]
                }
            ]
        }
    }
}


#: The MLflow server's own port (the chart Service's and the container's), and
#: its HTTPS front door: the post-Helm Service ``mlflow-tls``
#: (post-helm-mlflow-tls.yaml) in front of the ``mlflow-tls-proxy`` sidecar,
#: which terminates TLS with the ``mlflow-tls`` leaf and forwards to the
#: server on pod loopback.
_MLFLOW_SERVER_PORT = 5000
_MLFLOW_TLS_PORT = 5443

#: In-cluster names clients use to reach the MLflow tracking server. MLflow
#: 3.x's host-validation middleware matches the raw Host header (port
#: included — that is why both spellings are listed), and setting
#: ``allowed-hosts`` REPLACES its built-in localhost/private-IP allowance
#: rather than extending it, so the value override must carry the complete
#: list (see ``_mlflow_allowed_hosts``). The TLS sidecar forwards the
#: decrypted bytes unchanged, so an HTTPS client's Host header names the
#: ``mlflow-tls`` Service in whichever of its four DNS forms it dialled. A
#: plain literal, so the kind examples job can lift it from this source.
_MLFLOW_SERVICE_HOSTS = (
    "mlflow.monitoring",
    "mlflow.monitoring:5000",
    "mlflow-tls",
    "mlflow-tls:5443",
    "mlflow-tls.monitoring",
    "mlflow-tls.monitoring:5443",
    "mlflow-tls.monitoring.svc",
    "mlflow-tls.monitoring.svc:5443",
    "mlflow-tls.monitoring.svc.cluster.local",
    "mlflow-tls.monitoring.svc.cluster.local:5443",
)

#: Loopback spellings a browser sends through the access tunnel.
#:
#: ``gco monitoring open --service mlflow`` is the ONLY human path to this
#: server (ClusterIP, no Ingress), and it port-forwards to localhost — so the
#: browser sends ``Host: localhost:5000`` or ``Host: 127.0.0.1:5000``. Because
#: the flag replaces MLflow's built-in loopback allowance instead of extending
#: it, omitting these makes the documented UI path answer 403 "possible DNS
#: rebinding attack detected" while the server is perfectly healthy — the
#: in-cluster DNS spellings return 200 through the very same tunnel (caught
#: live 2026-08-15, taking the release screenshot).
#:
#: This restores upstream's own loopback posture rather than widening it: the
#: rebinding attack these checks exist for is an external DNS name resolving
#: to an internal address, which loopback literals cannot express. Reaching
#: the port at all still requires the authenticated SSM tunnel, and arbitrary
#: DNS names stay rejected.
_MLFLOW_TUNNEL_HOSTS = ("localhost", "localhost:5000", "127.0.0.1", "127.0.0.1:5000")


def _mlflow_allowed_hosts(vpc_endpoint_cidrs: list[str]) -> str:
    """Compose the MLflow ``allowed-hosts`` list from the deployment's CIDRs.

    The service-DNS and loopback spellings are static; the IP tail derives
    from ``vpc_endpoint_cidrs`` (single source of truth — the same context key
    the NetworkPolicy egress rules render) so widening the VPC range never
    needs a matching charts.yaml edit. Every group is load-bearing:
    Prometheus scrapes the pod IP directly, so dropping the pod-IP allowance
    403s every ServiceMonitor scrape (caught live 2026-08-14); the tunnel
    forwards to loopback, so dropping those 403s the only human UI path
    (caught live 2026-08-15).

    MLflow's allow-list is glob-based, so only octet-aligned prefixes convert
    exactly; other masks WIDEN to the containing octet boundary (capped at
    /24 granularity so the trailing ``.*`` still matches ``host:port``
    Host headers). Widening is the safe direction — this is Host-header
    hygiene layered over NetworkPolicies and a private ALB, and
    under-matching is what breaks scrapes.
    """
    patterns: list[str] = []
    for cidr in vpc_endpoint_cidrs:
        network = ipaddress.ip_network(cidr, strict=False)
        if network.version != 4:
            raise ValueError(
                f"vpc_endpoint_cidrs entry {cidr!r} is not IPv4; the MLflow "
                "allowed-hosts derivation only understands IPv4 globs"
            )
        octets = str(network.network_address).split(".")
        kept = min(max(network.prefixlen // 8, 1), 3)
        patterns.append(".".join(octets[:kept]) + ".*")
    return ",".join(dict.fromkeys([*_MLFLOW_SERVICE_HOSTS, *_MLFLOW_TUNNEL_HOSTS, *patterns]))


#: The service stages of the service Dockerfile, discovered rather than listed,
#: so ``_service_image_asset`` rejects an unknown service at synth instead of
#: at the image build.
_SERVICE_IMAGES = frozenset(discover_services())
#: Inputs no service image copies, left out of their asset hashes so an
#: unrelated edit does not churn them. Every service builds from the one
#: Dockerfile, so the list is the same for all of them.
_SERVICE_IMAGE_COMMON_EXCLUDES = (
    "cli/**",
    "gco/stacks/**",
    "dockerfiles/README.md",
    # .dockerignore keeps the TLS certificate manager's files for that
    # image's root-context build; no service image copies them.
    "lambda/**",
)


#: cdk.json ``vpc_endpoints`` service keys → CDK endpoint services. The key
#: sets are pinned to ``ConfigLoader``'s validation lists by
#: ``tests/test_regional_stack.py`` so a name the loader accepts always maps.
_GATEWAY_ENDPOINT_SERVICES: dict[str, ec2.GatewayVpcEndpointAwsService] = {
    "s3": ec2.GatewayVpcEndpointAwsService.S3,
    "dynamodb": ec2.GatewayVpcEndpointAwsService.DYNAMODB,
}
_INTERFACE_ENDPOINT_SERVICES: dict[str, ec2.InterfaceVpcEndpointAwsService] = {
    "sts": ec2.InterfaceVpcEndpointAwsService.STS,
    "ecr.api": ec2.InterfaceVpcEndpointAwsService.ECR,
    "ecr.dkr": ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER,
    "logs": ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS,
    "monitoring": ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_MONITORING,
    "sqs": ec2.InterfaceVpcEndpointAwsService.SQS,
    "ssm": ec2.InterfaceVpcEndpointAwsService.SSM,
    "secretsmanager": ec2.InterfaceVpcEndpointAwsService.SECRETS_MANAGER,
    "kms": ec2.InterfaceVpcEndpointAwsService.KMS,
    "eks": ec2.InterfaceVpcEndpointAwsService.EKS,
    "elasticfilesystem": ec2.InterfaceVpcEndpointAwsService.ELASTIC_FILESYSTEM,
    "bedrock-runtime": ec2.InterfaceVpcEndpointAwsService.BEDROCK_RUNTIME,
    # com.amazonaws.<region>.xray: the traced API services' OTLP span export.
    "xray": ec2.InterfaceVpcEndpointAwsService.XRAY,
}


#: CDK context key that force-enables optional Helm charts for one deploy
#: without editing cdk.json (comma-separated cdk.json helm-block key names,
#: e.g. ``--context helm_enabled_overrides=yunikorn,slurm``). The live release
#: validation harness uses this to exercise off-by-default schedulers against
#: an otherwise pristine checkout; it is equally useful for trying one
#: scheduler ahead of a config change. Overrides can only ENABLE — a chart
#: disabled by an operator stays disabled unless named here.
_HELM_OVERRIDE_CONTEXT_KEY = "helm_enabled_overrides"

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


#: Every cdk.json helm-block key _get_enabled_charts understands. Kept in
#: lockstep with its chart_map so an override typo fails the synth loudly
#: instead of silently deploying without the requested chart.
_HELM_CHART_CONFIG_KEYS = frozenset(
    {
        "aws_load_balancer_controller",
        "keda",
        "aws_efa_device_plugin",
        "aws_neuron_device_plugin",
        "volcano",
        "kuberay",
        "cert_manager",
        "slurm",
        "yunikorn",
        "kubeflow_trainer",
        "argocd",
        "crossplane",
        "kueue",
    }
)

#: Charts that are mandatory platform components; the cdk.json toggle is
#: ignored for these (see _get_enabled_charts for the rationale).
_MANDATORY_CHART_KEYS = frozenset({"aws_load_balancer_controller", "keda"})

#: Opt-in platform add-ons: an absent cdk.json block (or one without
#: ``enabled``) means OFF, unlike the historical charts whose missing key
#: defaults to on. A fork or an older cdk.json that predates the add-on must
#: never start installing Argo CD or Crossplane on its next deploy.
_OFF_BY_DEFAULT_CHART_KEYS = frozenset({"argocd", "crossplane"})

#: Stack-delete Helm uninstall task budgets (minutes) for the charts whose
#: installer deletes their custom resources before ``helm uninstall``
#: (``CHART_CUSTOM_RESOURCE_API_GROUPS`` in lambda/helm-installer/handler.py).
#: Every other chart but the LBC gets two minutes, which covers the 75-second
#: Helm process cap. A budget covers the handler's sequence with every call at
#: its own timeout: the 10 s release lookup, one 10 s discovery call per API
#: group and scope (namespaced and cluster-scoped, or the release namespace
#: alone for Argo CD), one 55 s delete per pass (a scope's last-deleted types
#: get a pass of their own) and the Helm uninstall's process cap. A pass whose
#: delete stalls goes on to strip finalizers and delete again, which can take
#: longer; the task then times out and the stack delete is retried.
#: tests/test_platform_addon_charts.py recomputes each sum from the handler.
_UNINSTALL_TIMEOUT_MINUTES: dict[str, int] = {
    # 10 + 4 x 10 + 2 x 55 + 195 = 355 s: KEDA also gets a dedicated
    # three-minute Helm deadline (195 s cap), as the last chart in the chain
    # whose Helm wait covers finalizing its CRDs (KEDA_UNINSTALL_TIMEOUT).
    "keda": 6,
    # 10 + 2 x 10 + 2 x 55 + 75 = 215 s.
    "kueue": 4,
    # 10 + 1 x 10 + 2 x 55 + 75 = 205 s (release namespace only; AppProjects
    # in a pass after the Applications).
    "argocd": 4,
    # 10 + 8 x 10 + 4 x 55 + 75 = 385 s (four API groups; packages in a pass
    # after the definitions and Compositions, in both scopes).
    "crossplane": 7,
    # 10 + 2 x 10 + 2 x 55 + 75 = 215 s. The Slinky cluster's NodeSets drain
    # their Slurm nodes and carry job-protection PDBs; the installer deletes
    # every slinky.slurm.net resource before `helm uninstall` so the
    # controller is still there to clear the finalizers.
    SLURM_CLUSTER_CHART_NAME: 4,
}

#: How the state machines wait for Global Accelerator to deploy this Region's
#: endpoint change: they retry the GA Lambda's AcceleratorNotDeployedError
#: every 30 seconds instead of having a Lambda wait in place. Another Region's
#: change in the same accelerator can stretch the wait past what one 15-minute
#: invocation allows. On live runs one Region's removal deployed in about 30
#: seconds, but two Regions removing theirs at once (``destroy-all
#: --parallel``) took 12 to 13 minutes, and in a ``deploy-all -p`` us-east-1's
#: registration waited 11.3 minutes because us-west-2 registered 4 minutes
#: after it.
#:
#: Teardown polls the removal for up to 20 minutes, which keeps the teardown
#: inside its 56-minute cap. Convergence polls the registration for up to 30
#: minutes; its state machine has two hours.
_GA_DEPLOYED_POLL_INTERVAL_SECONDS = 30
_GA_REMOVAL_POLL_ATTEMPTS = 40
_GA_REGISTRATION_POLL_ATTEMPTS = 60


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


def _parse_helm_enabled_overrides(raw: object) -> frozenset[str]:
    """Parse and validate the ``helm_enabled_overrides`` context value.

    Accepts a comma-separated string (the only shape the CDK CLI can pass
    with ``--context``) or a list of strings (cdk.json-style), returning the
    validated set of helm-block keys to force-enable. Unknown names raise at
    synth time with the valid list.
    """
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        names = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, list) and all(isinstance(part, str) for part in raw):
        names = [part.strip() for part in raw if part.strip()]
    else:
        raise ValueError(
            f"{_HELM_OVERRIDE_CONTEXT_KEY} must be a comma-separated string or string list"
        )
    unknown = sorted(set(names) - _HELM_CHART_CONFIG_KEYS)
    if unknown:
        valid = ", ".join(sorted(_HELM_CHART_CONFIG_KEYS))
        raise ValueError(
            f"Unknown {_HELM_OVERRIDE_CONTEXT_KEY} name(s): {', '.join(unknown)}. Valid: {valid}"
        )
    return frozenset(names)


def _helm_chart_enabled(
    helm_config: Mapping[str, Any],
    overrides: frozenset[str],
    config_key: str,
) -> bool:
    """Resolve one helm-block key's effective enablement.

    Single source of truth shared by _get_enabled_charts and the
    kubectl-applier gate replacements so the installed chart set and the
    gated manifests can never disagree: mandatory charts are always on, a
    context override forces on, and otherwise the cdk.json toggle decides
    (missing key defaults to enabled, matching the historical behavior —
    except the opt-in add-ons in ``_OFF_BY_DEFAULT_CHART_KEYS``, which
    default to disabled). The toggle is read strictly
    (:func:`~gco.config.config_loader.read_block_flag`): ``"true"`` reads as
    true and every other string fails, because ``bool("false")`` is true.
    """
    if config_key in _MANDATORY_CHART_KEYS or config_key in overrides:
        return True
    default = config_key not in _OFF_BY_DEFAULT_CHART_KEYS
    chart_config = helm_config.get(config_key, {})
    if not isinstance(chart_config, dict):
        return default
    return read_block_flag(chart_config, f"helm.{config_key}.enabled", default=default)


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

#: Namespaces whose pods GCO instruments itself (the traced API services in
#: gco-system) or must never mutate (model pods in gco-inference).
#: Application Signals auto-monitor in the CloudWatch Observability add-on
#: injects ADOT auto-instrumentation into matching workloads by default; it
#: would double-instrument the services and rewrite model pods.
_APPLICATION_SIGNALS_EXCLUDED_NAMESPACES = ("gco-system", "gco-inference")

#: Every language the add-on's auto-monitor can instrument (its
#: ``manager.applicationSignals.autoMonitor.exclude`` keys).
_APPLICATION_SIGNALS_LANGUAGES = ("java", "python", "dotnet", "nodejs")

#: Where every GCO TLS sidecar reads its cert-manager leaf; these are also the
#: ``gco.services.tls_proxy`` defaults.
_TLS_PROXY_KEYPAIR_DIR = "/var/run/gco/tls"

#: How long a chart-pod TLS sidecar waits for its leaf Secret. The Helm charts
#: start OpenCost, Grafana and MLflow before the post-Helm manifests create their
#: Certificates, so the Secret volume is optional and the sidecar polls for
#: the keypair instead of failing closed immediately.
_CHART_TLS_PROXY_KEYPAIR_WAIT_SECONDS = 1800

#: The service images run as this uid/gid (the synthesized ``gco`` user).
#: Chart pods run their own containers as other uids, so the sidecar sets it
#: explicitly; ``runAsNonRoot`` needs a numeric uid to verify a named user.
_SERVICE_IMAGE_UID = 1000


def _chart_tls_proxy_sidecar(
    *,
    name: str,
    image: str,
    port: int,
    upstream_port: int,
    secret_name: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the ``(container, volume)`` of a TLS sidecar for a Helm chart pod.

    OpenCost, Grafana and MLflow serve plain HTTP; the sidecar runs
    ``gco.services.tls_proxy`` from a GCO service image, terminates TLS on
    ``port`` (container port ``https``, which the post-Helm ``*-tls``
    Services target) with the cert-manager leaf in ``secret_name``, and
    forwards to ``127.0.0.1:upstream_port``.

    The Secret volume is ``optional`` and world-readable (``0444``): the
    chart pod starts before its Certificate exists, and GCO does not own the
    chart pod's uid/fsGroup. There is deliberately no readiness or startup
    probe, so the chart pod becomes Ready on its own container while the
    sidecar waits for the keypair (``TLS_PROXY_KEYPAIR_WAIT_SECONDS``); the
    tcpSocket liveness probe only starts after that wait budget.
    """
    # Leaves out what Kubernetes and tls_proxy already default to (the port
    # protocol, the keypair file paths under /var/run/gco/tls): these specs
    # ride in every convergence execution input and its SSM replay copy.
    volume_name = "gco-tls"
    container: dict[str, Any] = {
        "name": name,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["python", "-m", "gco.services.tls_proxy"],
        "ports": [{"name": "https", "containerPort": port}],
        "env": [
            {"name": "TLS_PROXY_PORT", "value": str(port)},
            {"name": "TLS_PROXY_UPSTREAM_HOST", "value": "127.0.0.1"},
            {"name": "TLS_PROXY_UPSTREAM_PORT", "value": str(upstream_port)},
            {
                "name": "TLS_PROXY_KEYPAIR_WAIT_SECONDS",
                "value": str(_CHART_TLS_PROXY_KEYPAIR_WAIT_SECONDS),
            },
        ],
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": _SERVICE_IMAGE_UID,
            "runAsGroup": _SERVICE_IMAGE_UID,
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "resources": {
            "requests": {"cpu": "10m", "memory": "32Mi"},
            "limits": {"cpu": "100m", "memory": "128Mi"},
        },
        "livenessProbe": {
            "tcpSocket": {"port": "https"},
            "initialDelaySeconds": _CHART_TLS_PROXY_KEYPAIR_WAIT_SECONDS + 60,
            "periodSeconds": 20,
            "timeoutSeconds": 5,
            "failureThreshold": 3,
        },
        "volumeMounts": [
            {"name": volume_name, "mountPath": _TLS_PROXY_KEYPAIR_DIR, "readOnly": True}
        ],
    }
    volume: dict[str, Any] = {
        "name": volume_name,
        "secret": {"secretName": secret_name, "optional": True, "defaultMode": 0o444},
    }
    return container, volume


def _helm_container_list_string(containers: list[dict[str, Any]]) -> str:
    """Render containers as the YAML block list a Grafana ``extraContainers`` needs.

    The Grafana subchart renders ``extraContainers`` with ``tpl`` into the
    pod's ``containers:`` sequence, so the value must be a *string* of block
    list items, not a list. The width is unbounded so no scalar is ever
    folded, which keeps CDK token markers inside the image URI intact until
    CloudFormation resolves them.
    """
    return yaml.safe_dump(
        containers,
        default_flow_style=False,
        sort_keys=False,
        width=2**31 - 1,
    )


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


def _load_helm_chart_order() -> list[str]:
    """Return helm chart names in their canonical install order.

    Reads ``lambda/helm-installer/charts.yaml`` (the source of truth, in file
    order) so the Step Functions state machine has exactly one task per chart,
    in the same order every deploy — kueue stays last because its mutating
    webhook intercepts every Job/Deployment. Missing or malformed chart data
    aborts synthesis rather than silently omitting every Helm install/uninstall.
    """
    charts_path = Path(__file__).resolve().parents[2] / "lambda" / "helm-installer" / "charts.yaml"
    try:
        with open(charts_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeError(f"Unable to load Helm chart order from {charts_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Helm chart config {charts_path} must be an object")
    charts = data.get("charts")
    if not isinstance(charts, dict) or not charts:
        raise RuntimeError(
            f"Helm chart config {charts_path} must contain a non-empty charts object"
        )
    if any(not isinstance(name, str) or not name for name in charts):
        raise RuntimeError(f"Helm chart config {charts_path} contains an invalid chart name")
    return list(charts)


class GCORegionalStack(Stack):
    """
    Regional resources stack for a single AWS region.

    Creates EKS cluster, load balancers, and supporting infrastructure
    for running GCO services in a specific region.

    Attributes:
        vpc: VPC with public/private subnets
        cluster: EKS Auto Mode cluster
    """

    @staticmethod
    def _create_irsa_role(
        scope: GCORegionalStack,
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

    def _create_vpc_flow_logs(self) -> None:
        """Create VPC Flow Logs for network traffic monitoring.

        Flow logs capture information about IP traffic going to and from
        network interfaces in the VPC. This is required for security
        monitoring and compliance (HIPAA, SOC2, etc.).
        """
        # Create CloudWatch Log Group for flow logs
        flow_log_group = logs.LogGroup(
            self,
            "VpcFlowLogGroup",
            # log_group_name intentionally omitted - let CDK generate unique name
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Create IAM role for VPC Flow Logs
        flow_log_role = iam.Role(
            self,
            "VpcFlowLogRole",
            assumed_by=iam.ServicePrincipal("vpc-flow-logs.amazonaws.com"),
        )

        flow_log_role.add_to_policy(
            iam.PolicyStatement(
                actions=[
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                    "logs:DescribeLogGroups",
                    "logs:DescribeLogStreams",
                ],
                resources=[flow_log_group.log_group_arn, f"{flow_log_group.log_group_arn}:*"],
            )
        )

        # Create VPC Flow Log
        ec2.FlowLog(
            self,
            "VpcFlowLog",
            resource_type=ec2.FlowLogResourceType.from_vpc(self.vpc),
            destination=ec2.FlowLogDestination.to_cloud_watch_logs(flow_log_group, flow_log_role),
            traffic_type=ec2.FlowLogTrafficType.ALL,
        )

    def _create_vpc_endpoints(self) -> None:
        """Create the VPC endpoints selected by ``cdk.json`` ``vpc_endpoints``.

        Gateway endpoints (S3, DynamoDB) are free route-table entries: with
        them, the platform's largest data path — model and dataset pulls,
        checkpoints, MLflow artifacts, cost reports — stops flowing through the
        NAT gateways' per-GB metering and never leaves the VPC. Interface
        endpoints are PrivateLink ENIs billed per AZ-hour, so they are opt-in;
        CDK gives each one a security group admitting HTTPS from the VPC CIDR
        and private DNS, so callers keep using the public service hostnames.

        NetworkPolicy egress is unaffected either way: S3 traffic still
        resolves to public S3 addresses that the route table steers into the
        endpoint, which is why 03-network-policies.yaml allows HTTPS by port
        rather than by destination.
        """
        selection = self.config.get_vpc_endpoints_config()
        self.vpc_gateway_endpoints: dict[str, ec2.GatewayVpcEndpoint] = {}
        self.vpc_interface_endpoints: dict[str, ec2.InterfaceVpcEndpoint] = {}
        for service in selection["gateway"]:
            self.vpc_gateway_endpoints[service] = self.vpc.add_gateway_endpoint(
                f"VpcEndpoint-{service}",
                service=_GATEWAY_ENDPOINT_SERVICES[service],
            )
        for service in selection["interface"]:
            self.vpc_interface_endpoints[service] = self.vpc.add_interface_endpoint(
                f"VpcEndpoint-{service.replace('.', '-')}",
                service=_INTERFACE_ENDPOINT_SERVICES[service],
                subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            )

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

    def _create_aws_custom_resource_role(self) -> None:
        """Pre-create the execution role shared by every ``AwsCustomResource``.

        CDK's ``cr.AwsCustomResource`` defaults to auto-generating a per-
        construct Lambda execution role from the ``policy=`` parameter.
        Internally, CDK deduplicates those auto-generated roles onto a
        single *singleton* provider Lambda (logical id prefix
        ``AWS679f53fac002430cb0da5b7982bd22872``), and merges each custom
        resource's policy statements onto that Lambda's role at stack
        create time. On cold deploys, CloudFormation invokes the Lambda
        within 2-3 seconds of attaching a new policy statement, which is
        faster than IAM's global propagation window. The symptom is a
        ``iam:PassRole NOT authorized`` failure on whichever addon role
        update happens to run right after its ``iam:PassRole`` policy
        statement was attached but before it had replicated.

        The fix is to create the role up front, attach every policy
        statement the stack will need during stack creation, and pass
        ``role=self.aws_custom_resource_role`` to every
        ``AwsCustomResource`` instead of ``policy=``. Because the role
        already exists — and its inline policy has had minutes to
        replicate by the time any ``AwsCustomResource`` actually fires —
        the race disappears entirely.

        This method creates the role with the one statement we can compute
        without a cluster reference (EKS ``UpdateAddon`` / ``DescribeAddon``
        scoped to this cluster). Every other statement is appended next to
        the custom resource that needs it, each on an exact ARN: an
        ``ssm:GetParameter`` per global-region parameter a reader resolves
        (``_grant_custom_resource_parameter_read``), and the ``iam:PassRole``
        statements for individual addon roles (EFS CSI, FSx CSI, CloudWatch
        Observability), appended by each ``_create_*_addon`` method after the
        corresponding IRSA role has been created.
        """
        self.aws_custom_resource_role = iam.Role(
            self,
            "AwsCustomResourceRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description=(
                "Shared execution role for every cr.AwsCustomResource in this "
                "stack. Pre-created to avoid the IAM policy propagation race "
                "that occurs when CDK auto-generates per-CR roles and the "
                "singleton provider Lambda fires before the freshly-attached "
                "policy has replicated globally."
            ),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                ),
            ],
        )

        # EKS UpdateAddon / DescribeAddon — used by the three updateAddon
        # custom resources (EFS CSI, FSx CSI, CloudWatch Observability).
        # Scoped to this cluster's addons by ARN.
        self.aws_custom_resource_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["eks:UpdateAddon", "eks:DescribeAddon"],
                resources=[
                    f"arn:{self.partition}:eks:{self.deployment_region}:{self.account}"
                    f":addon/{self.cluster_config.cluster_name}/*"
                ],
            )
        )

        # cdk-nag: the ``eks:UpdateAddon`` / ``eks:DescribeAddon`` statement
        # uses ``addon/<cluster>/*`` as its resource because the same shared
        # role is consumed by three different updateAddon custom resources
        # (EFS CSI, FSx CSI, CloudWatch Observability). Each addon has its
        # own ARN and we'd otherwise need three separate statements that each
        # grant access to a known addon name. The wildcard is scoped to a
        # single cluster in a single region in a single account — it cannot
        # be used against any addon belonging to a different cluster or a
        # different service.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            self.aws_custom_resource_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Scoped to a single EKS cluster's addons "
                        "(addon/<cluster>/*): the three updateAddon custom "
                        "resources share this role and the addons are created "
                        "later in the same stack. Every SSM read on the role "
                        "names its exact parameter ARN. The shared role pattern "
                        "itself is deliberate — see "
                        "_create_aws_custom_resource_role docstring for why "
                        "we pre-create instead of letting CDK auto-generate "
                        "per-CR roles."
                    ),
                    "appliesTo": [
                        f"Resource::arn:<AWS::Partition>:eks:{self.deployment_region}"
                        f":<AWS::AccountId>:addon/{self.cluster_config.cluster_name}/*",
                    ],
                },
            ],
        )

    def _grant_custom_resource_parameter_read(self, parameter_name: str) -> None:
        """Let the shared custom-resource role read one global-region parameter.

        Every ``AwsCustomResource`` that calls ``SSM getParameter`` runs as
        ``aws_custom_resource_role`` and reads a parameter another stack
        publishes in the global region under a name known at synthesis, so
        each reader grants itself exactly that ARN instead of the role
        holding a wildcard over the project's (or every) parameter.
        """
        self.aws_custom_resource_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:GetParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{self.config.get_global_region()}:"
                    f"{self.account}:parameter{parameter_name}"
                ],
            )
        )

    def _resolve_backend_tls_certificate_arn(self) -> str:
        """Read this region's stable imported ACM ARN from global-region SSM.

        The certificate manager publishes one fixed ARN per workload region.
        The regional Ingress consumes the token directly, which creates a
        CloudFormation dependency ensuring the certificate exists before the
        HTTPS listener is reconciled. The shared custom-resource role reads
        exactly this parameter.
        """
        project_name = self.config.get_project_name()
        parameter_name = backend_tls_certificate_arn_parameter_name(
            project_name, self.deployment_region
        )
        self._grant_custom_resource_parameter_read(parameter_name)
        reader = cr.AwsCustomResource(
            self,
            "GetBackendTlsCertificateArn",
            on_create=cr.AwsSdkCall(
                service="SSM",
                action="getParameter",
                parameters={"Name": parameter_name},
                region=self.config.get_global_region(),
                physical_resource_id=cr.PhysicalResourceId.of(
                    f"{project_name}-backend-tls-certificate-{self.deployment_region}"
                ),
            ),
            on_update=cr.AwsSdkCall(
                service="SSM",
                action="getParameter",
                parameters={"Name": parameter_name},
                region=self.config.get_global_region(),
            ),
            role=self.aws_custom_resource_role,
        )
        reader.node.add_dependency(self.aws_custom_resource_role)
        return str(reader.get_response_field("Parameter.Value"))

    def _service_image_asset(self, construct_id: str, service: str) -> ecr_assets.DockerImageAsset:
        """Build one platform service image: the ``service`` stage of the service Dockerfile.

        ``dockerfiles/Dockerfile.service`` builds every service; the target
        picks the service's final stage and the ``SERVICE`` build arg the
        dependency group its builder stage installs. The build context is the
        repository root because every service image ``COPY``s shared ``gco/``
        code, and the exclude list drops the inputs no service image copies
        so an unrelated edit does not churn its asset hash. All images target
        AMD64 (x86_64) only (an image asset is single-platform), so every pod
        that runs one pins ``kubernetes.io/arch: amd64``: the ``cpu-general``
        NodePool also provisions Graviton nodes.
        """
        if service not in _SERVICE_IMAGES:
            raise ValueError(
                f"{SERVICE_DOCKERFILE} has no service stage {service!r}; "
                f"known services: {', '.join(sorted(_SERVICE_IMAGES))}"
            )
        return ecr_assets.DockerImageAsset(
            self,
            construct_id,
            directory=".",
            file=SERVICE_DOCKERFILE,
            target=service,
            build_args=service_build_args(service),
            platform=ecr_assets.Platform.LINUX_AMD64,
            exclude=list(_SERVICE_IMAGE_COMMON_EXCLUDES),
        )

    def _create_container_images(self) -> None:
        """Build the platform service images as CDK Docker image assets.

        Every image is a ``DockerImageAsset``: CDK builds it at synth, pushes
        it to the bootstrap asset repository under a content-hash tag, and the
        manifests receive that URI through ``{{*_IMAGE}}`` replacements. The
        stack creates no ECR repositories of its own — three empty
        per-service repositories used to be declared here and were never
        pushed to or referenced; they only added resources to create, scan,
        and delete on every deploy.
        """

        self.health_monitor_image = self._service_image_asset(
            "HealthMonitorImage", "health-monitor"
        )
        self.manifest_processor_image = self._service_image_asset(
            "ManifestProcessorImage", "manifest-processor"
        )
        # The inference-only data-plane proxy is its own image. Keeping it
        # separate from manifest-processor prevents model traffic from sharing
        # its Kubernetes API/RBAC and queue-worker process surface.
        self.inference_proxy_image = self._service_image_asset(
            "InferenceProxyImage", "inference-proxy"
        )

        # Output image URIs for reference
        CfnOutput(
            self,
            "HealthMonitorImageUri",
            value=self.health_monitor_image.image_uri,
            description="Health Monitor Docker image URI",
        )

        CfnOutput(
            self,
            "ManifestProcessorImageUri",
            value=self.manifest_processor_image.image_uri,
            description="Manifest Processor Docker image URI",
        )

        CfnOutput(
            self,
            "InferenceProxyImageUri",
            value=self.inference_proxy_image.image_uri,
            description="Inference Proxy Docker image URI",
        )

        self.inference_monitor_image = self._service_image_asset(
            "InferenceMonitorImage", "inference-monitor"
        )

        CfnOutput(
            self,
            "InferenceMonitorImageUri",
            value=self.inference_monitor_image.image_uri,
            description="Inference Monitor Docker image URI",
        )

        # Build and push queue processor Docker image (if enabled).
        # The queue processor is a KEDA ScaledJob that consumes manifests from
        # the regional SQS queue. It can be disabled in cdk.json if users want
        # to implement their own consumer. When disabled, the post-helm-sqs-consumer.yaml
        # manifest is skipped (unreplaced template variables cause it to be skipped).
        self.queue_processor_enabled = read_block_flag(
            self.node.try_get_context("queue_processor"), "queue_processor.enabled", default=True
        )

        if self.queue_processor_enabled:
            self.queue_processor_image = self._service_image_asset(
                "QueueProcessorImage", "queue-processor"
            )

            CfnOutput(
                self,
                "QueueProcessorImageUri",
                value=self.queue_processor_image.image_uri,
                description="Queue Processor Docker image URI",
            )

        # Build and push the cost-monitor image only when the cost monitoring
        # pipeline deploys to this region — skipping the build keeps opted-out
        # deployments' synth/deploy time unchanged (same gating rationale as
        # the queue processor above).
        if self._cost_monitoring_active():
            self.cost_monitor_image = self._service_image_asset("CostMonitorImage", "cost-monitor")

            CfnOutput(
                self,
                "CostMonitorImageUri",
                value=self.cost_monitor_image.image_uri,
                description="Cost Monitor Docker image URI",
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
        )
        self.hyperpod.cluster.node.add_dependency(self.converge_trigger)
        # The VPC CNI add-on and the kubectl-applier both write
        # kube-system/amazon-vpc-cni (the network policy switch) with the same
        # value. Converging after the add-on exists makes the applier's
        # rendering the final word on both keys the live validation reads.
        self.converge_trigger.node.add_dependency(self.hyperpod.addons["vpc-cni"])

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

    def _transaction_search_active(self) -> bool:
        """Whether this region's stack manages CloudWatch Transaction Search."""
        tracing = self._tracing_config()
        return bool(tracing["enabled"]) and bool(tracing["enable_transaction_search"])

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

    # ── Shared toleration config for EKS add-ons ──────────────────────────
    # All GCO nodepools apply taints (nvidia.com/gpu, aws.amazon.com/neuron,
    # vpc.amazonaws.com/efa, and gco.aws/keep-warm on the keep-warm GPU pool)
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
        self.efs_csi_role = GCORegionalStack._create_irsa_role(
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
        self.cloudwatch_role = GCORegionalStack._create_irsa_role(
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
        self.service_account_role = GCORegionalStack._create_irsa_role(
            self,
            "ServiceAccountRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["gco-service-account"],
            namespaces=["gco-jobs", "gco-inference"],
        )

        self.inference_monitor_role = GCORegionalStack._create_irsa_role(
            self,
            "InferenceMonitorRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["gco-inference-monitor-sa"],
            namespaces=["gco-system"],
        )

        self.manifest_processor_role = GCORegionalStack._create_irsa_role(
            self,
            "ManifestProcessorRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["gco-manifest-processor-sa"],
            namespaces=["gco-system"],
        )

        self.inference_proxy_role = GCORegionalStack._create_irsa_role(
            self,
            "InferenceProxyRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["gco-inference-proxy-sa"],
            namespaces=["gco-system"],
        )

        self.health_monitor_role = GCORegionalStack._create_irsa_role(
            self,
            "HealthMonitorRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["gco-health-monitor-sa"],
            namespaces=["gco-system"],
        )

        if self._cost_monitoring_active():
            self.cost_monitor_role = GCORegionalStack._create_irsa_role(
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
        """Create the controller's exact OIDC-only IRSA role and v3.4.2 policy."""
        self.aws_load_balancer_controller_role = GCORegionalStack._create_irsa_role(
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
                        "This is the exact upstream AWS Load Balancer Controller v3.4.2 "
                        "IAM policy. Its Resource::* entries cover AWS APIs that cannot "
                        "be resource-scoped, while its wildcard ARN segments are limited "
                        "to the controller's supported EC2 and ELB resource types and "
                        "constrained by upstream cluster ownership tag conditions. The "
                        "role trust is restricted to kube-system/aws-load-balancer-controller."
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
        self.keda_operator_role = GCORegionalStack._create_irsa_role(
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
        # table writes and the cold-tier bucket lookup), which no job or model
        # pod can assume.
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

        self.mlflow_role = GCORegionalStack._create_irsa_role(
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

    def _cost_report_bucket_parameter_name(self) -> str:
        """SSM parameter (in the monitoring region) publishing the cost bucket name."""
        return f"{cost_report_ssm_parameter_prefix(self.config.get_project_name())}/name"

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

    def _alb_hostname_parameter_arn(self) -> str:
        """ARN of this Region's endpoint-registry parameter in the global region."""
        return (
            f"arn:{self.partition}:ssm:{self.config.get_global_region()}:{self.account}:"
            f"parameter/{self.config.get_project_name()}/alb-hostname-{self.deployment_region}"
        )

    @staticmethod
    def _global_accelerator_resource_arns(endpoint_group_arn: str) -> list[str]:
        """The endpoint group and its accelerator, the GA resources one Region touches.

        Endpoint-group actions authorize against the endpoint group's ARN and
        DescribeAccelerator against the accelerator's, which is the endpoint
        group ARN up to ``/listener/`` (the handler derives it the same way).
        """
        return [endpoint_group_arn, Fn.select(0, Fn.split("/listener/", endpoint_group_arn))]

    def _create_ga_registration_lambda(self) -> None:
        """Create the exact Gateway ALB discovery and endpoint-publication Lambda.

        Every partition uses this function to discover ``gco-system/gco-gateway``
        and publish its internal ALB hostname to the regional SSM registry.
        Commercial partitions additionally pass an endpoint-group ARN so the
        same exact ALB is registered with Global Accelerator.
        """
        project_name = self.config.get_project_name()

        # Create Lambda function for GA registration using external handler
        ga_registration_lambda = lambda_.Function(
            self,
            "GaRegistrationFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/ga-registration"),
            timeout=Duration.minutes(15),  # Max Lambda timeout; handler uses 14 min budget
            memory_size=256,
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            environment={
                "CLUSTER_NAME": self.cluster.cluster_name,
                "REGION": self.deployment_region,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )

        # Grant permissions
        ga_registration_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["eks:DescribeCluster"],
                resources=[self.cluster.cluster_arn],
            )
        )
        ga_registration_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "elasticloadbalancing:DescribeLoadBalancers",
                    "elasticloadbalancing:DescribeTags",  # Required for tag-based ALB detection
                ],
                resources=["*"],
            )
        )
        # The endpoint registry is one parameter per Region, written on
        # registration and removed on cleanup; the handler never reads it.
        ga_registration_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:PutParameter", "ssm:DeleteParameter"],
                resources=[self._alb_hostname_parameter_arn()],
            )
        )

        # Retain the access entry so asynchronous convergence cannot start
        # until the endpoint publisher can read the exact Gateway object.
        ga_registration_role = cast(iam.IRole, ga_registration_lambda.role)
        self.ga_registration_access_entry = eks.AccessEntry(
            self,
            "GaRegistrationLambdaAccessEntry",
            cluster=self.cluster,  # type: ignore[arg-type]
            principal=ga_registration_role.role_arn,
            access_policies=[
                eks.AccessPolicy.from_access_policy_name(
                    "AmazonEKSClusterAdminPolicy", access_scope_type=eks.AccessScopeType.CLUSTER
                )
            ],
        )

        # Allow the Lambda (and only the Lambda) to reach the EKS API: its
        # CDK-created security group is the source, like the kubectl-applier
        # and Helm installer rules, not the whole VPC CIDR.
        self.cluster.cluster_security_group.add_ingress_rule(
            peer=ga_registration_lambda.connections.security_groups[0],
            connection=ec2.Port.tcp(443),
            description="Allow GA registration Lambda to access EKS API",
        )

        # Global Accelerator exists only in supported partitions. Resolve its
        # endpoint group lazily there; regional endpoint publication itself is
        # unconditional and needs no GA lookup.
        self.endpoint_group_arn: str | None = None
        if self.global_accelerator_enabled:
            global_region = self.config.get_global_region()
            self._grant_custom_resource_parameter_read(
                f"/{project_name}/endpoint-group-{self.deployment_region}-arn"
            )
            get_endpoint_group_arn = cr.AwsCustomResource(
                self,
                "GetEndpointGroupArn",
                on_create=cr.AwsSdkCall(
                    service="SSM",
                    action="getParameter",
                    parameters={
                        "Name": f"/{project_name}/endpoint-group-{self.deployment_region}-arn"
                    },
                    region=global_region,
                    physical_resource_id=cr.PhysicalResourceId.of(
                        f"{project_name}-get-endpoint-group-arn-{self.deployment_region}"
                    ),
                ),
                on_update=cr.AwsSdkCall(
                    service="SSM",
                    action="getParameter",
                    parameters={
                        "Name": f"/{project_name}/endpoint-group-{self.deployment_region}-arn"
                    },
                    region=global_region,
                ),
                role=self.aws_custom_resource_role,
            )
            get_endpoint_group_arn.node.add_dependency(self.aws_custom_resource_role)
            self.endpoint_group_arn = get_endpoint_group_arn.get_response_field("Parameter.Value")
            ga_registration_lambda.add_to_role_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "globalaccelerator:AddEndpoints",
                        "globalaccelerator:RemoveEndpoints",
                        "globalaccelerator:UpdateEndpointGroup",
                        "globalaccelerator:DescribeEndpointGroup",
                        # Registration and teardown both read the accelerator
                        # status to poll for DEPLOYED after an endpoint change.
                        "globalaccelerator:DescribeAccelerator",
                    ],
                    resources=self._global_accelerator_resource_arns(self.endpoint_group_arn),
                )
            )

        # Invoked directly by the convergence state machine's final task.
        self.ga_registration_lambda = ga_registration_lambda

        # cdk-nag: ELB Describe access and the tracing grant are the role's
        # only Resource:* statements.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            ga_registration_lambda,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The endpoint-publication Lambda needs "
                        "elasticloadbalancing:DescribeLoadBalancers and DescribeTags to "
                        "resolve the exact Gateway-owned ALB; neither supports "
                        "resource-level permissions. The other Resource:* actions are "
                        "the X-Ray writes CDK adds for active tracing. Global Accelerator "
                        "access is limited to this Region's endpoint group and its "
                        "accelerator, and SSM to this Region's endpoint-registry parameter."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )

        # Wire the delete-time teardown guard that deregisters this region's ALB
        # from Global Accelerator before its VPC subnets are deleted.
        self._create_ga_deregistration_resource()

    def _create_ga_deregistration_resource(self) -> None:
        """Create the unconditional endpoint-registry delete guard.

        On stack deletion the guard always removes this region's SSM hostname.
        When an endpoint group exists it first deregisters the ALB and waits for
        Global Accelerator to release its managed ENIs. The resource therefore
        exists in every partition even though the GA portion is optional.
        """
        project_name = self.config.get_project_name()

        # Dedicated Lambda built from the SAME asset as the registration Lambda
        # (it reuses the shared remove/wait helpers, entry point
        # handler.on_delete_event). Deliberately NOT in the VPC: it only calls
        # the public Global Accelerator API and must not create its own ENIs in
        # the VPC it is helping to tear down.
        ga_deregistration_lambda = lambda_.Function(
            self,
            "GaDeregistrationFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.on_delete_event",
            code=lambda_source_code("lambda/ga-registration"),
            timeout=Duration.minutes(15),  # covers the GA redeploy wait budget
            memory_size=256,
            tracing=lambda_.Tracing.ACTIVE,
        )
        if self.endpoint_group_arn is not None:
            ga_deregistration_lambda.add_to_role_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "globalaccelerator:DescribeAccelerator",
                        "globalaccelerator:DescribeEndpointGroup",
                        "globalaccelerator:RemoveEndpoints",
                        "globalaccelerator:UpdateEndpointGroup",
                    ],
                    resources=self._global_accelerator_resource_arns(self.endpoint_group_arn),
                )
            )

        ga_deregistration_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:DeleteParameter"],
                resources=[self._alb_hostname_parameter_arn()],
            )
        )

        # Strict live validation retains the exact generation through the
        # provider's final delete invocation; its identity-fenced post-stack
        # cleanup removes it. Ordinary deployments retain DESTROY semantics.
        ga_deregistration_log_group = logs.LogGroup(
            self,
            "GaDeregistrationProviderLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=self.provider_log_group_removal_policy,
        )
        ga_deregistration_provider = cr.Provider(
            self,
            "GaDeregistrationProvider",
            on_event_handler=ga_deregistration_lambda,
            log_group=ga_deregistration_log_group,
        )

        deregistration_properties: dict[str, Any] = {
            "Region": self.deployment_region,
            "RegistryRegion": self.config.get_global_region(),
            "ProjectName": project_name,
        }
        if self.endpoint_group_arn is not None:
            deregistration_properties["EndpointGroupArn"] = self.endpoint_group_arn

        ga_deregistration = CustomResource(
            self,
            "GaDeregistration",
            service_token=ga_deregistration_provider.service_token,
            properties=deregistration_properties,
        )

        # Teardown ordering: this deregistration must run BEFORE the VPC (and its
        # public subnets, where Global Accelerator pins its managed ENIs) is
        # deleted. Depending on the VPC means CloudFormation creates the VPC
        # first and — critically — deletes this custom resource first on
        # teardown, releasing the GA ENIs so the subnets can be removed cleanly.
        self.ga_deregistration_resource = ga_deregistration
        ga_deregistration.node.add_dependency(self.vpc)
        ga_deregistration.node.add_dependency(ga_deregistration_log_group)

        # cdk-nag: the tracing grant is the role's only Resource:* statement.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            ga_deregistration_lambda,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The only Resource:* actions are the X-Ray writes CDK adds for "
                        "active tracing. Where Global Accelerator is enabled, the delete "
                        "guard's Global Accelerator actions are limited to this Region's "
                        "endpoint group and its accelerator, and its SSM delete to this "
                        "Region's endpoint-registry parameter."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )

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

    def _get_volcano_image_mirror_config(self) -> dict[str, Any]:
        """Parse the ``volcano_image_mirror`` block from cdk.json.

        Returns a normalized dict ``{enabled, ecr_namespace}``. Validation is
        strict so a misconfiguration fails at synth rather than silently leaving
        Volcano pointed at docker.io.

        - ``enabled`` (default False) — master toggle.
        - ``ecr_namespace`` (default ``"<project_name>/dockerhub"``, i.e.
          ``gco/dockerhub`` for the stock project) — the ECR repository
          namespace the mirrored Volcano images live under. Must start with
          ``<project_name>/`` so it inherits the project's existing
          ``<project_name>/*`` machinery (node pull access, replication rule,
          trusted-registry allow-list) with no extra IAM, and must be a valid
          (possibly nested) ECR repository path.
        """
        raw = self.node.try_get_context("volcano_image_mirror") or {}
        if not isinstance(raw, dict):
            raise ValueError(f"volcano_image_mirror must be a mapping, got {type(raw).__name__}")

        # The mirror namespace lives under this deployment's project prefix
        # (``<project_name>/``) so it inherits the project's ECR access,
        # replication rule, and trusted-registry allow-list (#139). Defaults to
        # ``<project_name>/dockerhub`` — ``gco/dockerhub`` for the stock project.
        project_prefix = f"{self.config.get_project_name()}/"
        enabled = read_block_flag(raw, "volcano_image_mirror.enabled", default=False)
        ecr_namespace = (
            str(raw.get("ecr_namespace", f"{project_prefix}dockerhub")).strip().strip("/")
        )

        if not enabled:
            return {"enabled": False, "ecr_namespace": ecr_namespace}

        # Must live under the project prefix and be a valid nested ECR repo
        # path (lowercase alphanumerics + . _ - per segment, slash-separated).
        if not ecr_namespace.startswith(project_prefix):
            raise ValueError(
                f"volcano_image_mirror.ecr_namespace must start with {project_prefix!r} so it "
                f"inherits the project's {project_prefix}* ECR access/replication, got "
                f"{ecr_namespace!r}"
            )
        segment = r"[a-z0-9]+(?:[._-][a-z0-9]+)*"
        if not re.fullmatch(rf"{segment}(?:/{segment})+", ecr_namespace):
            raise ValueError(
                "volcano_image_mirror.ecr_namespace must be a valid ECR repository "
                f"path (lowercase alphanumerics + . _ - per slash-separated segment), "
                f"got {ecr_namespace!r}"
            )

        return {"enabled": True, "ecr_namespace": ecr_namespace}

    def _configure_volcano_image_mirror(self) -> None:
        """Resolve the optional Volcano image-mirror registry (no infra).

        Volcano is the only default chart whose images live exclusively on
        docker.io (``volcanosh/vc-*``). On a cold EKS Auto Mode cluster those
        anonymous pulls are slow / rate-limited, so Volcano's blocking
        ``helm --wait`` could never finish inside the installer Lambda's
        wall-clock guard and the whole add-on batch looped on it.

        The fix is to mirror Volcano's pinned images into the project's own ECR
        under ``gco/*`` and point Volcano's ``basic.image_registry`` there, so
        the cluster makes fast, same-account ECR pulls with the pull-only node
        role it already has — no Docker Hub credential, no pull-through cache
        rule, and no registry permissions policy. The mirror itself is populated
        out-of-band (``gco images mirror``) before the add-ons
        converge; this method only computes the registry override and creates no
        CloudFormation resources.

        Sets ``self.volcano_mirror_registry`` to
        ``<account>.dkr.ecr.<region>.<url-suffix>/<ecr_namespace>`` that
        ``_helm_chart_value_overrides`` feeds into Volcano's
        ``basic.image_registry``; left ``None`` when disabled.
        """
        # Always define the attribute so downstream code can branch on it.
        self.volcano_mirror_registry: str | None = None

        cfg = self._get_volcano_image_mirror_config()
        if not cfg["enabled"]:
            return

        ecr_namespace = cfg["ecr_namespace"]
        self.volcano_mirror_registry = (
            f"{self.account}.dkr.ecr.{self.deployment_region}.{self.url_suffix}/{ecr_namespace}"
        )

    def _helm_chart_value_overrides_json(self) -> str:
        """The chart value overrides as the JSON string both Helm custom resources carry.

        CloudFormation hands a custom resource's properties to its provider
        with every number and boolean turned into a string. Values a chart
        renders with ``toYaml`` then reach the API server with the wrong type:
        the TLS sidecars' Secret volume (``optional: "true"``,
        ``defaultMode: "292"``) and OpenCost's sidecar container (ports,
        probes, ``runAsNonRoot``) fail server-side apply, and a ``false``
        toggle becomes the truthy string ``"false"``. One JSON string keeps
        every override's type; CloudFormation still resolves the tokens inside
        it, and the Helm orchestrator and teardown provider decode it before
        building their execution input.
        """
        return str(self.to_json_string(self._helm_chart_value_overrides()))

    def _helm_chart_value_overrides(self) -> dict[str, Any]:
        """Per-chart helm value overrides injected into the install payload.

        Returned dict is JSON-encoded (``_helm_chart_value_overrides_json``)
        into the ``Charts`` property of the ``HelmInstallCharts`` and
        ``HelmTeardown`` custom resources; the installer deep-merges each
        chart's ``values`` over ``charts.yaml``. The mandatory
        ``aws-load-balancer-controller`` chart always receives the cluster,
        region, VPC, and dedicated IRSA role values. Optional overrides are:

        - ``volcano``: point ``basic.image_registry`` at the project's ECR
          image mirror when enabled, so every Volcano image (controller,
          scheduler, admission webhook, and the pre-install admission-init
          hook) resolves from ECR instead of docker.io. The upstream names
          (``volcanosh/vc-*``) are preserved, so each resolves to
          ``<mirror_registry>/volcanosh/vc-*``.
        - ``kube-prometheus-stack``: inject the ``cdk.json``-derived dynamic
          values (Grafana/Prometheus/Alertmanager persistence sizes, Prometheus
          retention, the gp3 ``storageClassName``, the GPU/Neuron/EFA
          node-exporter tolerations, and Grafana's TLS sidecar built from the
          manifest-processor image) over the static hardening values in
          ``charts.yaml`` when ``cluster_observability.enabled`` is true.
        - ``opencost``: the cluster identity and the OpenCost TLS sidecar
          built from the cost-monitor image, while cost monitoring deploys.
        - ``mlflow``: the artifact destination, IRSA role, claim size, the
          complete host allow-list and the MLflow TLS sidecar built from the
          manifest-processor image, while MLflow deploys
          (``_mlflow_chart_values``).
        - ``argocd``: the repo-server size and optional CPU autoscaler from
          ``helm.argocd.repo_server`` (``gco.argocd_config.argocd_chart_values``)
          whenever the chart installs, by the cdk.json toggle or a run-scoped
          ``helm_enabled_overrides``.

        The result is never empty because Gateway API requires the controller.
        """
        overrides: dict[str, Any] = {
            "aws-load-balancer-controller": {
                "values": {
                    "clusterName": self.cluster.cluster_name,
                    "region": self.deployment_region,
                    "vpcId": self.vpc.vpc_id,
                    "serviceAccount": {
                        "annotations": {
                            "eks.amazonaws.com/role-arn": (
                                self.aws_load_balancer_controller_role.role_arn
                            )
                        }
                    },
                }
            }
        }

        if getattr(self, "volcano_mirror_registry", None):
            overrides["volcano"] = {
                "values": {
                    "basic": {
                        "image_registry": self.volcano_mirror_registry,
                    }
                }
            }

        if self.config.get_cluster_observability_enabled():
            overrides["kube-prometheus-stack"] = self._observability_chart_values()

        if self._cost_monitoring_active():
            overrides["opencost"] = self._opencost_chart_values()

        if self._mlflow_active():
            overrides["mlflow"] = self._mlflow_chart_values()

        # The same enablement helper that selects the chart, so a run-scoped
        # helm_enabled_overrides=argocd install gets the configured sizing too.
        helm_config = self.node.try_get_context("helm") or {}
        enabled_overrides = _parse_helm_enabled_overrides(
            self.node.try_get_context(_HELM_OVERRIDE_CONTEXT_KEY)
        )
        if _helm_chart_enabled(helm_config, enabled_overrides, "argocd"):
            overrides["argocd"] = {"values": argocd_chart_values(self._argocd_config())}

        # The Slurm cluster: every deployment-specific value (partitions as
        # NodeSets, accounting, storage, metrics, login, the ScaledObjects) is
        # rendered from helm.slurm; charts.yaml keeps only pins and sizing.
        # The FSx scratch mount follows this region's own fsx_lustre toggle.
        if _helm_chart_enabled(helm_config, enabled_overrides, "slurm"):
            overrides[SLURM_CLUSTER_CHART_NAME] = {
                "values": slurm_chart_values(
                    self._slurm_config(), fsx_enabled=self._slurm_fsx_enabled()
                )
            }

        return overrides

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

    def _mlflow_chart_values(self) -> dict[str, Any]:
        """Build the MLflow value overrides that carry deployment tokens.

        These things are dynamic — everything static (image pin, PVC
        wiring, resources, posture toggles) lives in ``charts.yaml``:

        - ``mlflow.artifactsDestination``: run artifacts go to the
          cluster-shared bucket under ``mlflow-artifacts/<region>/`` —
          region-suffixed because each regional tracking server numbers
          experiments independently, so a shared root would interleave
          unrelated runs' artifacts. The server proxies artifact traffic
          (``--serve-artifacts`` is the server default), so client pods
          never need S3 credentials of their own.
        - ``serviceAccount.annotations``: the IRSA role ARN, which is how
          the server-side artifact proxy gets its S3 credentials.
        - ``storage.size``: the metadata claim size from
          ``cluster_observability.mlflow.persistence_size``.
        - ``server.value_options.allowed_hosts``: the complete
          host-validation allow-list — service DNS plus wildcard patterns
          derived from ``vpc_endpoint_cidrs`` (see
          ``_mlflow_allowed_hosts``); the deep merge keeps the static
          ``workers`` value while replacing the charts.yaml DNS-only
          fallback with this full list.
        - ``extraContainers``/``extraVolumes``: the ``mlflow-tls-proxy``
          sidecar, from the manifest-processor image like Grafana's. It
          terminates verified TLS on 5443 (the ``mlflow-tls`` Service that
          gco-jobs clients call, trusting the ``gco-internal-ca`` bundle
          trust-manager publishes there) and forwards to the server on
          loopback 5000, with the ``mlflow-tls`` leaf mounted from an
          optional Secret volume. The server keeps its plaintext 5000 for
          the chart's probes, the ServiceMonitor and the tunnel. The chart
          renders both keys with ``toYaml``, so they are lists.
        - ``nodeSelector``: the service images are amd64 only, so the pod
          is pinned to amd64 nodes.
        - ``affinity``: ``_LARGE_MEMORY_NODE_AFFINITY``, so the ~1.7 GiB
          server lands on an instance with more than 4 GiB (see the constant).
        """
        s3_destination = (
            f"s3://{self.cluster_shared_identity.name}/mlflow-artifacts/{self.deployment_region}"
        )
        vpc_endpoint_cidrs = self.node.try_get_context("vpc_endpoint_cidrs") or ["10.0.0.0/16"]
        sidecar, tls_volume = _chart_tls_proxy_sidecar(
            name="mlflow-tls-proxy",
            image=self.manifest_processor_image.image_uri,
            port=_MLFLOW_TLS_PORT,
            upstream_port=_MLFLOW_SERVER_PORT,
            secret_name="mlflow-tls",  # nosec B106  # Kubernetes Secret name, not a credential
        )
        return {
            "values": {
                "mlflow": {
                    "artifactsDestination": s3_destination,
                },
                "serviceAccount": {
                    "annotations": {
                        "eks.amazonaws.com/role-arn": self.mlflow_role.role_arn,
                    },
                },
                "storage": {
                    "size": str(
                        self.config.get_cluster_observability_config()["mlflow"]["persistence_size"]
                    ),
                },
                "server": {
                    "value_options": {
                        "allowed_hosts": _mlflow_allowed_hosts(vpc_endpoint_cidrs),
                    },
                },
                "extraContainers": [sidecar],
                "extraVolumes": [tls_volume],
                "nodeSelector": {"kubernetes.io/arch": "amd64"},
                "affinity": _LARGE_MEMORY_NODE_AFFINITY,
            }
        }

    def _opencost_chart_values(self) -> dict[str, Any]:
        """Build the OpenCost value overrides that carry deployment tokens.

        Only the cluster identity is dynamic — every static hardening value
        (Prometheus wiring, ServiceMonitor, resource limits, security
        contexts) lives in ``charts.yaml``. The identity is
        ``opencost.exporter.defaultClusterId`` — the value OpenCost stamps on
        every allocation row, which is what lets the multi-region Athena data
        distinguish clusters. The chart's root-level ``clusterName`` is NOT
        set here: that value is the Kubernetes DNS zone (``cluster.local``)
        used to build the Prometheus URL, and overriding it with the EKS
        cluster name breaks in-cluster DNS resolution.

        The ``opencost-tls-proxy`` sidecar is dynamic too, because it runs
        from the cost-monitor image: it terminates verified TLS on 9443 (the
        ``opencost-tls`` Service the cost-monitor calls) and forwards to the
        exporter API on loopback 9003, with the ``opencost-tls`` leaf mounted
        from an optional Secret volume (chart key ``extraVolumes``). The
        service images are built for amd64 only, so the pod is pinned to
        amd64 nodes (``opencost.nodeSelector``).
        """
        sidecar, volume = _chart_tls_proxy_sidecar(
            name="opencost-tls-proxy",
            image=self.cost_monitor_image.image_uri,
            port=9443,
            upstream_port=9003,
            secret_name="opencost-tls",  # nosec B106  # Kubernetes Secret name, not a credential
        )
        return {
            "values": {
                "opencost": {
                    "exporter": {
                        "defaultClusterId": self.cluster.cluster_name,
                    },
                    "extraContainers": [sidecar],
                    "nodeSelector": {"kubernetes.io/arch": "amd64"},
                },
                "extraVolumes": [volume],
            }
        }

    def _observability_chart_values(self) -> dict[str, Any]:
        """Build the kube-prometheus-stack value overrides from cdk.json.

        Sizes/retention come from ``cluster_observability`` in ``cdk.json``; the
        gp3 ``storageClassName`` is the shared ``_OBSERVABILITY_STORAGE_CLASS``
        (also the name of the gated StorageClass manifest), and the
        node-exporter tolerations reuse the shared accelerator-node tolerations
        so the DaemonSet schedules on tainted GPU/Neuron/EFA nodes. Deep-merged
        by the installer over the static hardening values in ``charts.yaml``.

        Grafana also gets the ``grafana-tls-proxy`` sidecar, which runs from
        the manifest-processor image: verified TLS on 3443 (the
        ``grafana-tls`` Service the admin-password rotator calls) forwarded
        to Grafana on loopback 3000, with the ``grafana-tls`` leaf mounted
        from an optional Secret volume. The Grafana subchart renders
        ``extraContainers`` through ``tpl`` as a YAML string, while
        ``extraContainerVolumes`` is a list. The service images are amd64
        only, so the Grafana pod is pinned to amd64 nodes. Grafana and
        Prometheus also carry ``_LARGE_MEMORY_NODE_AFFINITY`` (instances with
        more than 4 GiB; see the constant for the live evidence).
        """
        obs = self.config.get_cluster_observability_config()
        storage_class = _OBSERVABILITY_STORAGE_CLASS
        grafana_sidecar, grafana_tls_volume = _chart_tls_proxy_sidecar(
            name="grafana-tls-proxy",
            image=self.manifest_processor_image.image_uri,
            port=3443,
            upstream_port=3000,
            secret_name="grafana-tls",  # nosec B106  # Kubernetes Secret name, not a credential
        )
        return {
            "values": {
                "grafana": {
                    "persistence": {
                        "storageClassName": storage_class,
                        "size": obs["grafana"]["persistence_size"],
                    },
                    "extraContainers": _helm_container_list_string([grafana_sidecar]),
                    "extraContainerVolumes": [grafana_tls_volume],
                    "nodeSelector": {"kubernetes.io/arch": "amd64"},
                    "affinity": _LARGE_MEMORY_NODE_AFFINITY,
                },
                "prometheus": {
                    "prometheusSpec": {
                        "affinity": _LARGE_MEMORY_NODE_AFFINITY,
                        "retention": obs["prometheus"]["retention"],
                        "storageSpec": {
                            "volumeClaimTemplate": {
                                "spec": {
                                    "storageClassName": storage_class,
                                    "resources": {
                                        "requests": {
                                            "storage": obs["prometheus"]["persistence_size"],
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
                "alertmanager": {
                    "enabled": obs["alertmanager"]["enabled"],
                    "alertmanagerSpec": {
                        "storage": {
                            "volumeClaimTemplate": {
                                "spec": {
                                    "storageClassName": storage_class,
                                    "resources": {
                                        "requests": {
                                            "storage": obs["alertmanager"]["persistence_size"],
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
                "prometheus-node-exporter": {
                    "tolerations": GCORegionalStack._ADDON_NODE_TOLERATIONS,
                },
            }
        }

    def _get_enabled_helm_charts(self) -> list[str]:
        """Return the list of Helm charts to install based on cdk.json helm config.

        Reads the 'helm' section from cdk.json context. Each key maps to one or
        more Helm chart names. Charts are returned in dependency order with Kueue
        last (its webhook intercepts all Job/Deployment mutations).
        """
        helm_config = self.node.try_get_context("helm") or {}

        # Mapping from cdk.json helm key → Helm chart name(s) in charts.yaml
        # Order matters: dependencies first, Kueue last
        chart_map: list[tuple[str, list[str]]] = [
            ("aws_load_balancer_controller", ["aws-load-balancer-controller"]),
            ("keda", ["keda"]),
            ("aws_efa_device_plugin", ["aws-efa-device-plugin"]),
            ("aws_neuron_device_plugin", ["aws-neuron-device-plugin"]),
            ("volcano", ["volcano"]),
            ("kuberay", ["kuberay-operator"]),
            ("cert_manager", ["cert-manager"]),
            ("slurm", ["slinky-slurm-operator", "slinky-slurm"]),
            ("yunikorn", ["yunikorn"]),
            ("kubeflow_trainer", ["kubeflow-trainer"]),
            ("argocd", ["argocd"]),
            # One toggle installs Crossplane and its Crossview dashboard.
            ("crossplane", ["crossplane", "crossview"]),
            ("kueue", ["kueue"]),  # Must be last
        ]

        # Charts that are mandatory platform components and cannot be disabled
        # via cdk.json (see _MANDATORY_CHART_KEYS). KEDA is always installed:
        # it backs the built-in SQS queue processor (a ScaledJob) and is the
        # only metrics bridge that lets autoscalers consume GPU/CloudWatch
        # metrics (the keda-metrics-apiserver serves external.metrics.k8s.io).
        # Disabling it would silently break both, so the cdk.json toggle is
        # ignored for KEDA. A `helm_enabled_overrides` context value (see
        # _parse_helm_enabled_overrides) can force optional charts on for one
        # deploy without editing cdk.json.
        if {key for key, _names in chart_map} != _HELM_CHART_CONFIG_KEYS:
            raise RuntimeError(
                "chart_map keys drifted from _HELM_CHART_CONFIG_KEYS; update both together"
            )
        overrides = _parse_helm_enabled_overrides(
            self.node.try_get_context(_HELM_OVERRIDE_CONTEXT_KEY)
        )

        enabled_charts = []
        for config_key, chart_names in chart_map:
            if _helm_chart_enabled(helm_config, overrides, config_key):
                enabled_charts.extend(chart_names)

        # kube-prometheus-stack is driven by the separate on-by-default
        # cluster_observability toggle (not the helm block), so include it here
        # when enabled. Its install order comes from its file position in
        # charts.yaml (before kueue), not from where it sits in this list — the
        # installer runs one task per chart in charts.yaml order and skips any
        # task whose chart is absent from this enabled set.
        if self.config.get_cluster_observability_enabled():
            enabled_charts.append("kube-prometheus-stack")

        # OpenCost is driven by the on-by-default cost_monitoring toggle and
        # additionally requires observability (its Prometheus data source).
        # charts.yaml places it after kube-prometheus-stack so the Prometheus
        # Operator CRDs exist before its ServiceMonitor renders.
        if self._cost_monitoring_active():
            enabled_charts.append("opencost")

        # MLflow is driven by the on-by-default cluster_observability.mlflow
        # sub-toggle and requires observability itself (monitoring namespace,
        # gp3 StorageClass, ServiceMonitor discovery, tunnel access path).
        # trust-manager comes with it: it publishes the internal CA bundle
        # MLflow's gco-jobs clients verify the tracking server's HTTPS
        # listener against, and nothing else uses it. charts.yaml orders it
        # right after cert-manager, which issues its webhook certificate.
        if self._mlflow_active():
            enabled_charts.extend(("trust-manager", "mlflow"))

        # HyperPod nodes run HyperPod's AMI, not EKS Auto Mode's, so the GPUs on
        # them are advertised by the NVIDIA device plugin, pinned to those nodes
        # by the capacity-provider label (values in charts.yaml).
        if self._hyperpod_active():
            enabled_charts.append("nvidia-device-plugin")

        return enabled_charts

    def _create_helm_installer_lambda(self) -> None:
        """Create Lambda function to install Helm charts (KEDA, NVIDIA DRA, etc.).

        This Lambda uses Helm to install charts that require complex setup
        (TLS certificates, CRDs, etc.) that are difficult to manage via raw manifests.

        Charts installed:
        - KEDA: Kubernetes Event-Driven Autoscaling (mandatory, always installed)
        - Volcano, KubeRay, Kueue, cert-manager, and other schedulers (toggle via cdk.json)
        """
        project_name = self.config.get_project_name()

        # Create IAM role for Helm installer Lambda
        helm_lambda_role = iam.Role(
            self,
            "HelmInstallerLambdaRole",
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

        # DescribeCluster (endpoint and CA for the kubeconfig) is the
        # handler's only EKS call; Kubernetes rights come from the access
        # entry below and the token is a presigned sts:GetCallerIdentity URL.
        helm_lambda_role.add_to_policy(
            iam.PolicyStatement(
                actions=["eks:DescribeCluster"],
                resources=[self.cluster.cluster_arn],
            )
        )

        # Create security group for Helm installer Lambda
        helm_lambda_sg = ec2.SecurityGroup(
            self,
            "HelmInstallerLambdaSG",
            vpc=self.vpc,
            description="Security group for Helm installer Lambda to access EKS cluster",
            security_group_name=f"{project_name}-helm-lambda-sg-{self.deployment_region}",
            allow_all_outbound=True,
        )

        # Allow Lambda to access EKS cluster API
        self.cluster.cluster_security_group.add_ingress_rule(
            peer=helm_lambda_sg,
            connection=ec2.Port.tcp(443),
            description="Allow Helm installer Lambda to access EKS API",
        )

        # Build Docker image for Helm installer Lambda
        # Points at helm-installer-build/ which is rebuilt fresh every deploy
        # by _build_helm_installer_lambda() in cli/stacks.py
        ecr_assets.DockerImageAsset(
            self,
            "HelmInstallerImage",
            directory="lambda/helm-installer-build",
            platform=ecr_assets.Platform.LINUX_AMD64,
        )

        # Create Lambda function using Docker image
        # Store function name as string attribute for cross-stack references
        # This avoids CDK cross-environment resolution issues when account is unresolved
        self.helm_installer_lambda_function_name = f"{project_name}-helm-{self.deployment_region}"
        self.helm_installer_lambda = lambda_.DockerImageFunction(
            self,
            "HelmInstallerFunction",
            function_name=self.helm_installer_lambda_function_name,
            code=lambda_.DockerImageCode.from_image_asset(
                directory="lambda/helm-installer-build",
                platform=ecr_assets.Platform.LINUX_AMD64,
            ),
            timeout=Duration.minutes(15),
            memory_size=1024,
            architecture=lambda_.Architecture.X86_64,
            role=helm_lambda_role,
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            security_groups=[helm_lambda_sg],
            environment={
                "CLUSTER_NAME": self.cluster.cluster_name,
                "REGION": self.deployment_region,
                "PROJECT_NAME": project_name,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )

        # Allow the installer to record per-chart add-on status to SSM so the
        # add-on layer's health is observable out-of-band (decoupled from the
        # CloudFormation rollback path). Read back via `gco stacks addons-status`.
        helm_lambda_role.add_to_policy(
            iam.PolicyStatement(
                actions=["ssm:PutParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{self.deployment_region}:{self.account}:"
                    f"parameter/{project_name}/addons/*"
                ],
            )
        )

        # Add EKS access entry for the Lambda role
        self.helm_installer_access_entry = eks.AccessEntry(
            self,
            "HelmInstallerLambdaAccessEntry",
            cluster=self.cluster,  # type: ignore[arg-type]
            principal=helm_lambda_role.role_arn,
            access_policies=[
                eks.AccessPolicy.from_access_policy_name(
                    "AmazonEKSClusterAdminPolicy", access_scope_type=eks.AccessScopeType.CLUSTER
                )
            ],
        )

        # ------------------------------------------------------------------
        # Step Functions state machine: one task per chart, in charts.yaml
        # order. Each chart gets its own retry + Step Functions console
        # visibility, and — critically — no single Lambda invocation is bound
        # by the 15-minute Lambda limit, so a slow operator (e.g. a cold NVIDIA
        # image pull) just costs extra retries instead of failing the deploy.
        # ------------------------------------------------------------------
        chart_order = _load_helm_chart_order()

        def _chart_task(chart_name: str) -> sfn_tasks.LambdaInvoke:
            task = sfn_tasks.LambdaInvoke(
                self,
                f"HelmChart-{chart_name}",
                lambda_function=self.helm_installer_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "install_chart",
                        "Chart": chart_name,
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                        "EnabledCharts": sfn.JsonPath.list_at("$.EnabledCharts"),
                        "Charts": sfn.JsonPath.object_at("$.Charts"),
                        "KedaOperatorRoleArn": sfn.JsonPath.string_at("$.KedaOperatorRoleArn"),
                    }
                ),
                payload_response_only=True,
                # Keep the execution input intact so the next chart task can
                # still read $.ClusterName, $.EnabledCharts, etc.
                result_path="$.lastChart",
                task_timeout=sfn.Timeout.duration(Duration.minutes(16)),
            )
            # Per-chart retry with backoff. A cold image pull or a webhook race
            # clears on a later attempt; only after exhausting these does the
            # chart (and the deploy) fail.
            task.add_retry(
                errors=["States.ALL"],
                max_attempts=4,
                interval=Duration.seconds(30),
                backoff_rate=2.0,
                max_delay=Duration.minutes(5),
            )
            return task

        def _kubectl_task(task_id: str, *, post_helm: bool) -> sfn_tasks.LambdaInvoke:
            """One kubectl-apply pass (base or post-Helm) as a state-machine task.

            Reads ClusterName / Region / ImageReplacements from the execution
            input; the handler raises on any manifest failure so the task's
            Retry/Catch can react.
            """
            task = sfn_tasks.LambdaInvoke(
                self,
                task_id,
                lambda_function=self.kubectl_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "apply_manifests",
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                        "ImageReplacements": sfn.JsonPath.object_at("$.ImageReplacements"),
                        "PostHelm": "true" if post_helm else "false",
                    }
                ),
                payload_response_only=True,
                # Keep the execution input intact so later tasks still read
                # $.ClusterName, $.ImageReplacements, $.EndpointGroupArn, etc.
                result_path="$.lastApply",
                task_timeout=sfn.Timeout.duration(Duration.minutes(15)),
            )
            task.add_retry(
                errors=["States.ALL"],
                max_attempts=3,
                interval=Duration.seconds(30),
                backoff_rate=2.0,
                max_delay=Duration.minutes(3),
            )
            return task

        def _manifest_validation_task() -> sfn_tasks.LambdaInvoke:
            """Require every effective raw manifest object to exist and be ready."""
            task = sfn_tasks.LambdaInvoke(
                self,
                "ValidateKubernetesManifests",
                lambda_function=self.kubectl_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "validate_manifests",
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                        "ImageReplacements": sfn.JsonPath.object_at("$.ImageReplacements"),
                        "DeploymentToken": sfn.JsonPath.string_at("$.DeploymentToken"),
                    }
                ),
                payload_response_only=True,
                result_path="$.manifestValidation",
                task_timeout=sfn.Timeout.duration(Duration.minutes(15)),
            )
            # Cold EKS Auto Mode clusters can need more than the original
            # ~9-minute retry schedule for node capacity, cert-manager Secrets,
            # PDBs, and EndpointSlices to converge. Validation is read-only;
            # eight retries sample through ~21 minutes without replaying apply.
            task.add_retry(
                errors=["States.ALL"],
                max_attempts=8,
                interval=Duration.minutes(1),
                backoff_rate=2.0,
                max_delay=Duration.minutes(3),
            )
            return task

        def _helm_validation_task() -> sfn_tasks.LambdaInvoke:
            """Require every configured Helm release and rendered object to be ready."""
            task = sfn_tasks.LambdaInvoke(
                self,
                "ValidateHelmReleases",
                lambda_function=self.helm_installer_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "validate_releases",
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                        "EnabledCharts": sfn.JsonPath.list_at("$.EnabledCharts"),
                        "Charts": sfn.JsonPath.object_at("$.Charts"),
                        "DeploymentToken": sfn.JsonPath.string_at("$.DeploymentToken"),
                    }
                ),
                payload_response_only=True,
                result_path="$.helmValidation",
                task_timeout=sfn.Timeout.duration(Duration.minutes(16)),
            )
            task.add_retry(
                errors=["States.ALL"],
                max_attempts=4,
                interval=Duration.minutes(1),
                backoff_rate=2.0,
                max_delay=Duration.minutes(3),
            )
            return task

        def _endpoint_publication_task() -> sfn_tasks.LambdaInvoke:
            """Publish the exact Gateway ALB and optionally register it with GA."""
            payload: dict[str, Any] = {
                "Action": "publish_gateway_endpoint",
                "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                "Region": sfn.JsonPath.string_at("$.Region"),
                "RegistryRegion": sfn.JsonPath.string_at("$.RegistryRegion"),
                "ProjectName": sfn.JsonPath.string_at("$.ProjectName"),
            }
            if self.global_accelerator_enabled:
                payload["EndpointGroupArn"] = sfn.JsonPath.string_at("$.EndpointGroupArn")
                # The configured health-check contract is a synth-time
                # constant, so it is baked into the task payload as literals
                # rather than threaded through the execution input: replayed
                # pre-upgrade inputs (`gco stacks addons install`) carry no
                # such keys, and a JsonPath reference to an absent input key
                # would fail the whole convergence pipeline. The handler's
                # defaults match the values it historically hardcoded.
                ga_config = self.config.get_global_accelerator_config()
                payload["GaHealthCheckPath"] = ga_config.get("health_check_path", "/api/v1/health")
                payload["GaHealthCheckInterval"] = ga_config.get("health_check_interval", 30)
                payload["GaHealthCheckThreshold"] = ga_config.get("health_check_threshold", 3)

            task = sfn_tasks.LambdaInvoke(
                self,
                "PublishGatewayEndpoint",
                lambda_function=self.ga_registration_lambda,
                payload=sfn.TaskInput.from_object(payload),
                payload_response_only=True,
                result_path="$.endpointPublication",
                task_timeout=sfn.Timeout.duration(Duration.minutes(16)),
            )
            if self.global_accelerator_enabled:
                # The handler registers the ALB, then raises this until the
                # accelerator has deployed the change; only then does it
                # publish the registry parameter. Every step is idempotent, so
                # each retry re-checks the same registration.
                task.add_retry(
                    errors=["AcceleratorNotDeployedError"],
                    interval=Duration.seconds(_GA_DEPLOYED_POLL_INTERVAL_SECONDS),
                    max_attempts=_GA_REGISTRATION_POLL_ATTEMPTS,
                    backoff_rate=1.0,
                )
            task.add_retry(
                errors=["States.ALL"],
                max_attempts=3,
                interval=Duration.seconds(30),
                backoff_rate=2.0,
                max_delay=Duration.minutes(3),
            )
            return task

        chart_tasks = [_chart_task(name) for name in chart_order]

        # The state machine owns the full convergence pipeline:
        #   base apply -> Helm charts -> post-Helm apply -> exhaustive raw
        #   manifest validation -> exhaustive Helm/rendered-object validation
        #   -> unconditional Gateway endpoint publication, with optional Global
        #      Accelerator registration.
        #
        # Individual chart failures still continue so every release gets an
        # install attempt and diagnostic. The terminal validators then make the
        # overall execution fail unless every expected object and release is
        # present and ready. Post-Helm apply, both validators, and endpoint
        # publication deliberately have no catch-to-success path: topology may
        # trust only an exact SUCCEEDED execution for the current deployment
        # token.
        done = sfn.Succeed(self, "HelmInstallComplete")
        base_apply = _kubectl_task("ApplyBaseManifests", post_helm=False)
        post_apply = _kubectl_task("ApplyPostHelmManifests", post_helm=True)
        manifest_validation = _manifest_validation_task()
        helm_validation = _helm_validation_task()

        endpoint_publication = _endpoint_publication_task()
        post_apply.next(manifest_validation)
        manifest_validation.next(helm_validation)
        helm_validation.next(endpoint_publication)
        endpoint_publication.next(done)

        if chart_tasks:
            for i, task in enumerate(chart_tasks):
                next_state: sfn.IChainable = (
                    chart_tasks[i + 1] if i + 1 < len(chart_tasks) else post_apply
                )
                task.add_catch(
                    next_state,
                    errors=["States.ALL"],
                    result_path="$.lastChartError",
                )
                task.next(next_state)
            base_apply.next(chart_tasks[0])
        else:  # pragma: no cover - charts.yaml is always present in the repo
            base_apply.next(post_apply)

        # base apply has NO catch on purpose: a persistent base-manifest failure
        # fails the execution rather than converging onto an incomplete base.
        start_state: sfn.IChainable = base_apply

        helm_sm_log_group = logs.LogGroup(
            self,
            "HelmInstallStateMachineLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.helm_install_state_machine = sfn.StateMachine(
            self,
            "HelmInstallStateMachine",
            definition_body=sfn.DefinitionBody.from_chainable(start_state),
            state_machine_type=sfn.StateMachineType.STANDARD,
            timeout=Duration.hours(2),
            tracing_enabled=True,
            logs=sfn.LogOptions(destination=helm_sm_log_group, level=sfn.LogLevel.ALL),
        )

        # Thin fire-and-forget provider: onEvent starts the execution and
        # returns immediately. It does no Helm/Kubernetes work, so it never
        # approaches the Lambda timeout — all the heavy lifting lives in the
        # state machine, which converges charts in the background.
        helm_orchestrator_on_event = lambda_.Function(
            self,
            "HelmOrchestratorOnEvent",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.on_event",
            code=lambda_source_code("lambda/helm-orchestrator"),
            timeout=Duration.minutes(1),
            memory_size=256,
            environment={
                "STATE_MACHINE_ARN": self.helm_install_state_machine.state_machine_arn,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )
        self.helm_install_state_machine.grant_start_execution(helm_orchestrator_on_event)
        self.helm_install_state_machine.grant_execution(
            helm_orchestrator_on_event,
            "states:StopExecution",
            "states:DescribeExecution",
        )

        # Let on_event persist the execution input to SSM so the add-on install
        # can be replayed out-of-band (gco stacks addons install) without the
        # CLI reconstructing chart config or the KEDA role ARN.
        helm_orchestrator_on_event.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "ssm:PutParameter",
                    "ssm:GetParameter",
                    "ssm:DeleteParameter",
                ],
                resources=[
                    f"arn:{self.partition}:ssm:{self.deployment_region}:{self.account}:"
                    f"parameter/{project_name}/addons/*"
                ],
            )
        )

        # HelmInstallCharts depends on this explicit bounded-retention group,
        # forcing the trigger's final provider invocation to finish before
        # CloudFormation removes the group.
        self.helm_installer_provider = cr.Provider(
            self,
            "HelmInstallerProvider",
            on_event_handler=helm_orchestrator_on_event,
            log_group=self.helm_installer_provider_log_group,
        )

        # Unlike create/update convergence, stack deletion must be synchronous:
        # Helm releases can own admission webhooks, load balancers, and CRs that
        # have to disappear while the Kubernetes API and installer AccessEntry
        # still exist. A delete-only provider waits on a reverse-order state
        # machine and fails CloudFormation if any real uninstall fails.
        self._create_helm_teardown(chart_order)

        # cdk-nag suppressions for the install path.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            helm_lambda_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The only Resource:* statement is xray:PutTraceSegments and "
                        "xray:PutTelemetryRecords, which CDK adds for active Lambda "
                        "tracing and X-Ray grants only on Resource:*. EKS access is "
                        "DescribeCluster on this cluster's ARN, SSM writes are limited "
                        "to /<project>/addons/*, and the Kubernetes permissions the "
                        "charts need come from the cluster access entry rather than IAM."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )
        # The state machine role (auto-generated) invokes the worker Lambda
        # across versions using the AWS-standard ``:*`` qualifier that cannot be
        # enumerated at synth time.
        acknowledge_nag_findings(
            self.helm_install_state_machine,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The state machine invokes the helm worker Lambda; CDK grants "
                        "lambda:InvokeFunction with the :* version qualifier, which is the "
                        "standard form and cannot be narrowed at synth time."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )
        acknowledge_nag_findings(
            helm_orchestrator_on_event,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Lambda active tracing requires X-Ray write APIs against "
                        "Resource::*, as X-Ray does not expose resource-level "
                        "permissions for these telemetry calls."
                    ),
                    "appliesTo": ["Resource::*"],
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "If execution metadata persistence fails, the orchestrator must "
                        "stop the just-started convergence execution before CloudFormation "
                        "can roll back. This grant is limited to executions of the single "
                        "regional Helm install state machine."
                    ),
                    "appliesTo": [
                        "Resource::arn:<AWS::Partition>:states:<AWS::Region>:"
                        "<AWS::AccountId>:execution:"
                        '{"Fn::Select":[6,{"Fn::Split":[":",'
                        '{"Ref":"HelmInstallStateMachine7DB71CDC"}]}]}:*'
                    ],
                },
            ],
        )

        # The cr.Provider framework auto-generates a framework-onEvent Lambda and
        # its role (and, were an is_complete_handler set, a waiter state machine —
        # which this fire-and-forget provider does NOT create). None of these are
        # configurable by us: the framework role invokes our handler Lambda via
        # the standard ``<lambda-arn>:*`` version qualifier that cannot be narrowed
        # at synth time. Suppress the relevant rules across the whole provider
        # subtree; appliesTo is omitted because the findings are granted on
        # CDK-managed resources we do not author. The SF1/SF2/X-Ray entries are
        # retained defensively to cover any helper state machine the framework may
        # emit across CDK versions; they are harmless no-ops when none exists.
        acknowledge_nag_findings(
            self.helm_installer_provider,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "CDK custom-resource provider framework roles invoke the "
                        "orchestrator Lambdas via the standard '<lambda-arn>:*' version "
                        "qualifier, which cannot be enumerated at synth time."
                    ),
                    "appliesTo": [
                        "Resource::<HelmOrchestratorOnEventD0D51D9B.Arn>:*",
                    ],
                },
                {
                    "id": "AwsSolutions-SF1",
                    "reason": (
                        "The waiter state machine is auto-generated by the CDK "
                        "cr.Provider framework and does not expose log configuration; "
                        "ALL-event logging cannot be enabled on it."
                    ),
                },
                {
                    "id": "AwsSolutions-SF2",
                    "reason": (
                        "The waiter state machine is auto-generated by the CDK "
                        "cr.Provider framework and does not expose tracing "
                        "configuration; X-Ray cannot be enabled on it."
                    ),
                },
                {
                    "id": "Serverless-StepFunctionStateMachineXray",
                    "reason": (
                        "The waiter state machine is auto-generated by the CDK "
                        "cr.Provider framework and does not expose tracing "
                        "configuration; X-Ray cannot be enabled on it."
                    ),
                },
            ],
        )

    def _create_helm_teardown(self, chart_order: list[str]) -> None:
        """Create the synchronous, reverse-order Helm stack-delete path.

        Create/update remain fire-and-forget through ``HelmInstallCharts``. This
        separate custom resource is a no-op for those events, but on Delete it
        starts a state machine whose per-chart tasks call ``uninstall_chart`` in
        reverse install order. The provider polls to terminal state, so a failed
        release blocks deletion before EKS authentication or the API disappears.
        """

        lbc_chart = "aws-load-balancer-controller"
        if not chart_order or chart_order[0] != lbc_chart:
            raise RuntimeError(
                "aws-load-balancer-controller must be the first Helm chart for safe teardown"
            )

        provider_code = lambda_source_code("lambda/helm-installer")
        drain_checker = lambda_.Function(
            self,
            "HelmTeardownDrainChecker",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="teardown_provider.drain_install_executions",
            code=provider_code,
            timeout=Duration.minutes(1),
            memory_size=256,
            environment={
                "INSTALL_STATE_MACHINE_ARN": self.helm_install_state_machine.state_machine_arn,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )

        def _uninstall_task(chart_name: str) -> sfn_tasks.LambdaInvoke:
            timeout_minutes = (
                5 if chart_name == lbc_chart else _UNINSTALL_TIMEOUT_MINUTES.get(chart_name, 2)
            )
            task = sfn_tasks.LambdaInvoke(
                self,
                f"HelmUninstallChart-{chart_name}",
                lambda_function=self.helm_installer_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "uninstall_chart",
                        "Chart": chart_name,
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                        "EnabledCharts": sfn.JsonPath.list_at("$.EnabledCharts"),
                        "Charts": sfn.JsonPath.object_at("$.Charts"),
                        "KedaOperatorRoleArn": sfn.JsonPath.string_at("$.KedaOperatorRoleArn"),
                    }
                ),
                payload_response_only=True,
                result_path="$.lastChart",
                task_timeout=sfn.Timeout.duration(Duration.minutes(timeout_minutes)),
            )
            return task

        def _drain_check_task() -> sfn_tasks.LambdaInvoke:
            return sfn_tasks.LambdaInvoke(
                self,
                "CheckRunningConvergence",
                lambda_function=drain_checker,
                payload=sfn.TaskInput.from_object({}),
                payload_response_only=True,
                result_path="$.drainCheck",
                task_timeout=sfn.Timeout.duration(Duration.minutes(1)),
            )

        def _quiesce_task() -> sfn_tasks.LambdaInvoke:
            task = sfn_tasks.LambdaInvoke(
                self,
                "QuiesceHealthMonitor",
                lambda_function=self.helm_installer_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "quiesce_health_monitor",
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                    }
                ),
                payload_response_only=True,
                result_path="$.healthMonitorQuiesce",
                task_timeout=sfn.Timeout.duration(Duration.minutes(3)),
            )
            return task

        def _endpoint_cleanup_branch() -> sfn.IChainable:
            """Fence SSM/GA publication after all endpoint writers are quiesced.

            The cleanup task deletes the registry parameter and submits the GA
            endpoint removal. With Global Accelerator the branch then polls
            until the accelerator has deployed that removal, so the Gateway's
            ALB is not deleted while GA can still route to it.
            """
            payload: dict[str, Any] = {
                "Action": "cleanup_gateway_endpoint",
                "Region": sfn.JsonPath.string_at("$.Region"),
                "RegistryRegion": sfn.JsonPath.string_at("$.RegistryRegion"),
                "ProjectName": sfn.JsonPath.string_at("$.ProjectName"),
            }
            if self.global_accelerator_enabled:
                payload["EndpointGroupArn"] = sfn.JsonPath.string_at("$.EndpointGroupArn")
            cleanup = sfn_tasks.LambdaInvoke(
                self,
                "CleanupGatewayEndpoint",
                lambda_function=self.ga_registration_lambda,
                payload=sfn.TaskInput.from_object(payload),
                payload_response_only=True,
                result_path="$.endpointCleanup",
                task_timeout=sfn.Timeout.duration(Duration.minutes(2)),
            )
            if not self.global_accelerator_enabled:
                return cleanup
            confirm = sfn_tasks.LambdaInvoke(
                self,
                "ConfirmAcceleratorDeployed",
                lambda_function=self.ga_registration_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "check_accelerator_deployed",
                        "EndpointGroupArn": sfn.JsonPath.string_at("$.EndpointGroupArn"),
                    }
                ),
                payload_response_only=True,
                result_path="$.acceleratorDeployed",
                task_timeout=sfn.Timeout.duration(Duration.minutes(1)),
            )
            # Only the handler's not-yet-deployed signal is retried. A describe
            # failure such as AccessDenied fails the teardown as itself.
            confirm.add_retry(
                errors=["AcceleratorNotDeployedError"],
                interval=Duration.seconds(_GA_DEPLOYED_POLL_INTERVAL_SECONDS),
                max_attempts=_GA_REMOVAL_POLL_ATTEMPTS,
                backoff_rate=1.0,
            )
            return cleanup.next(confirm)

        def _gateway_cleanup_task() -> sfn_tasks.LambdaInvoke:
            return sfn_tasks.LambdaInvoke(
                self,
                "DeleteGatewayResources",
                lambda_function=self.kubectl_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "delete_gateway_resources",
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                    }
                ),
                payload_response_only=True,
                result_path="$.gatewayCleanup",
                task_timeout=sfn.Timeout.duration(Duration.minutes(5)),
            )

        non_lbc_tasks = [
            _uninstall_task(name) for name in reversed(chart_order) if name != lbc_chart
        ]
        endpoint_cleanup = _endpoint_cleanup_branch()
        pre_gateway_cleanup = sfn.Parallel(
            self,
            "CleanupEndpointAndCharts",
            result_path="$.preGatewayCleanup",
        )
        pre_gateway_cleanup.branch(endpoint_cleanup)
        if non_lbc_tasks:
            for index, task in enumerate(non_lbc_tasks[:-1]):
                task.next(non_lbc_tasks[index + 1])
            pre_gateway_cleanup.branch(non_lbc_tasks[0])

        lbc_uninstall = _uninstall_task(lbc_chart)
        gateway_cleanup = _gateway_cleanup_task()
        done = sfn.Succeed(self, "HelmTeardownComplete")
        quiesce = _quiesce_task()

        quiesce.next(pre_gateway_cleanup)
        pre_gateway_cleanup.next(gateway_cleanup)
        gateway_cleanup.next(lbc_uninstall)
        lbc_uninstall.next(done)

        # StopExecution cannot cancel a Lambda invocation already in flight,
        # and ListExecutions is eventually consistent. The provider stops the
        # initially visible executions before this unconditional 16-minute
        # drain. The checker then stops any late-visible work and loops through
        # another complete drain interval before quiescence. The SSM teardown
        # fence blocks supported convergence entrypoints from creating new work.
        drain_in_flight = sfn.Wait(
            self,
            "DrainInFlightConvergence",
            time=sfn.WaitTime.seconds_path("$.WaitForInFlightSeconds"),
        )
        drain_check = _drain_check_task()
        late_work = sfn.Choice(self, "LateConvergenceFound")
        drain_in_flight.next(drain_check)
        drain_check.next(late_work)
        late_work.when(
            sfn.Condition.number_greater_than("$.drainCheck.StoppedExecutions", 0),
            drain_in_flight,
        ).otherwise(quiesce)
        start_state: sfn.IChainable = drain_in_flight

        teardown_log_group = logs.LogGroup(
            self,
            "HelmTeardownStateMachineLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.helm_teardown_state_machine = sfn.StateMachine(
            self,
            "HelmTeardownStateMachine",
            definition_body=sfn.DefinitionBody.from_chainable(start_state),
            state_machine_type=sfn.StateMachineType.STANDARD,
            # 16m drain + 1m drain check + 3m quiesce + max(2m endpoint cleanup
            # + 20m accelerator poll, the ordinary chart chain) + 5m Gateway
            # deletion + 5m LBC uninstall = 52m. The chain's per-chart task
            # timeouts (2m; _UNINSTALL_TIMEOUT_MINUTES for charts whose custom
            # resources are deleted first) are ceilings for a stalled release,
            # not expected durations: a chart that is not installed returns in
            # seconds, so the chain's real length is set by the installed
            # charts. The 56m cap leaves three minutes for the provider's final
            # poll inside CloudFormation's one-hour ceiling.
            timeout=Duration.minutes(56),
            tracing_enabled=True,
            logs=sfn.LogOptions(destination=teardown_log_group, level=sfn.LogLevel.ALL),
        )

        teardown_on_event = lambda_.Function(
            self,
            "HelmTeardownOnEvent",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="teardown_provider.on_event",
            code=provider_code,
            timeout=Duration.minutes(1),
            memory_size=256,
            environment={
                "TEARDOWN_STATE_MACHINE_ARN": self.helm_teardown_state_machine.state_machine_arn,
                "INSTALL_STATE_MACHINE_ARN": self.helm_install_state_machine.state_machine_arn,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )
        teardown_is_complete = lambda_.Function(
            self,
            "HelmTeardownIsComplete",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="teardown_provider.is_complete",
            code=provider_code,
            timeout=Duration.minutes(1),
            memory_size=256,
            environment={
                "TEARDOWN_STATE_MACHINE_ARN": self.helm_teardown_state_machine.state_machine_arn,
                "INSTALL_STATE_MACHINE_ARN": self.helm_install_state_machine.state_machine_arn,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )
        self.helm_teardown_state_machine.grant_start_execution(teardown_on_event)
        self.helm_teardown_state_machine.grant_read(teardown_is_complete)
        install_execution_detail = (
            "Resource::arn:<AWS::Partition>:states:<AWS::Region>:<AWS::AccountId>:execution:"
            '{"Fn::Select":[6,{"Fn::Split":[":",'
            '{"Ref":"HelmInstallStateMachine7DB71CDC"}]}]}:*'
        )
        teardown_execution_detail = (
            "Resource::arn:<AWS::Partition>:states:<AWS::Region>:<AWS::AccountId>:execution:"
            '{"Fn::Select":[6,{"Fn::Split":[":",'
            '{"Ref":"HelmTeardownStateMachine1C15895F"}]}]}:*'
        )
        for handler in (teardown_on_event, drain_checker):
            self.helm_install_state_machine.grant(
                handler,
                "states:ListExecutions",
            )
            self.helm_install_state_machine.grant_execution(
                handler,
                "states:StopExecution",
                "states:DescribeExecution",
            )
        teardown_on_event.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:PutParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{self.deployment_region}:{self.account}:"
                    f"parameter/{self.config.get_project_name()}/addons/"
                    f"{self.deployment_region}/_teardown"
                ],
            )
        )

        # Strict live validation preserves this generation until exact
        # post-stack cleanup. Ordinary deployments retain DESTROY semantics.
        provider_log_group = logs.LogGroup(
            self,
            "HelmTeardownProviderLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=self.provider_log_group_removal_policy,
        )
        self.helm_teardown_provider = cr.Provider(
            self,
            "HelmTeardownProvider",
            on_event_handler=teardown_on_event,
            is_complete_handler=teardown_is_complete,
            query_interval=Duration.seconds(15),
            total_timeout=Duration.minutes(59),
            log_group=provider_log_group,
        )
        teardown_properties: dict[str, Any] = {
            "ClusterName": self.cluster.cluster_name,
            "Region": self.deployment_region,
            "RegistryRegion": self.config.get_global_region(),
            "ProjectName": self.config.get_project_name(),
            "EnabledCharts": self._get_enabled_helm_charts(),
            "Charts": self._helm_chart_value_overrides_json(),
            "KedaOperatorRoleArn": self.keda_operator_role.role_arn,
        }
        if self.endpoint_group_arn is not None:
            teardown_properties["EndpointGroupArn"] = self.endpoint_group_arn
        self.helm_teardown_resource = CustomResource(
            self,
            "HelmTeardown",
            service_token=self.helm_teardown_provider.service_token,
            properties=teardown_properties,
        )
        self.helm_teardown_resource.node.add_dependency(self.cluster)
        self.helm_teardown_resource.node.add_dependency(self.helm_installer_access_entry)
        self.helm_teardown_resource.node.add_dependency(self.kubectl_lambda_access_entry)
        self.helm_teardown_resource.node.add_dependency(self.helm_install_state_machine)
        self.helm_teardown_resource.node.add_dependency(self.aws_load_balancer_controller_policy)
        self.helm_teardown_resource.node.add_dependency(provider_log_group)

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            self.helm_teardown_state_machine,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The teardown state machine's X-Ray integration requires "
                        "Resource::*, and its Lambda task grants use CDK's required :* "
                        "version qualifier. The drain-checker detail names the single "
                        "dedicated function created by this stack."
                    ),
                    "appliesTo": [
                        "Resource::*",
                        "Resource::<HelmTeardownDrainCheckerCCF8D9D1.Arn>:*",
                    ],
                },
            ],
        )
        acknowledge_nag_findings(
            drain_checker,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The drain checker uses X-Ray Resource::* APIs and stops only "
                        "runtime-generated executions of the single regional Helm install "
                        "state machine before Kubernetes teardown."
                    ),
                    "appliesTo": ["Resource::*", install_execution_detail],
                }
            ],
        )
        for handler in (teardown_on_event, teardown_is_complete):
            acknowledge_nag_findings(
                handler,
                [
                    {
                        "id": "AwsSolutions-IAM5",
                        "reason": (
                            "X-Ray write APIs require Resource::*. StopExecution and "
                            "DescribeExecution are otherwise limited to runtime-generated "
                            "execution ARNs belonging to the two regional Helm state machines."
                        ),
                        "appliesTo": [
                            "Resource::*",
                            install_execution_detail,
                            teardown_execution_detail,
                        ],
                    }
                ],
            )
        acknowledge_nag_findings(
            self.helm_teardown_provider,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The CDK provider framework invokes only versioned onEvent/isComplete "
                        "handlers and its generated waiter invokes only its versioned timeout "
                        "and completion handlers; every wildcard is a Lambda qualifier."
                    ),
                    "appliesTo": [
                        "Resource::<HelmTeardownIsComplete5ECB4605.Arn>:*",
                        "Resource::<HelmTeardownOnEvent3DB6F756.Arn>:*",
                        ("Resource::<HelmTeardownProviderframeworkisComplete3D7339F4.Arn>:*"),
                        ("Resource::<HelmTeardownProviderframeworkonTimeout3415E5E9.Arn>:*"),
                    ],
                },
                {
                    "id": "AwsSolutions-SF1",
                    "reason": (
                        "The provider waiter state machine is generated by CDK and does not "
                        "expose logging configuration."
                    ),
                },
                {
                    "id": "AwsSolutions-SF2",
                    "reason": (
                        "The provider waiter state machine is generated by CDK and does not "
                        "expose tracing configuration."
                    ),
                },
                {
                    "id": "Serverless-StepFunctionStateMachineXray",
                    "reason": (
                        "The provider waiter state machine is generated by CDK and does not "
                        "expose tracing configuration."
                    ),
                },
            ],
        )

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
        # annotation). Note: the current CDK implementation collects these
        # acknowledgments app-wide per rule ID, so this quiets W9008
        # everywhere — attaching it here records this cluster as the
        # provenance in the report, and the five cdk-nag packs' own
        # RDS storage-encryption rules remain scoped and would still fail
        # a genuinely unencrypted instance elsewhere.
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
        # live release validation deploys it for real. Same app-wide
        # collection caveat as W9008 above; the compensating controls are
        # those live checks, which a stale spec enum cannot see.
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

    def _create_fsx_csi_driver_addon(self, file_system: fsx.CfnFileSystem) -> None:
        """Create FSx CSI Driver add-on for Kubernetes integration.

        The FSx CSI driver enables Kubernetes pods to mount FSx for Lustre
        file systems as persistent volumes; ``file_system`` is the one it mounts.
        """
        # Create IAM role for FSx CSI Driver using IRSA + Pod Identity
        self.fsx_csi_role = GCORegionalStack._create_irsa_role(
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
