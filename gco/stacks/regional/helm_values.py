"""Which Helm charts the regional cluster installs, and the values the stack injects.

The enablement rules (the cdk.json ``helm`` toggles, the mandatory charts, the
run-scoped ``helm_enabled_overrides`` context), the optional Volcano image
mirror, and the deploy-time values for MLflow, OpenCost and
kube-prometheus-stack, including the TLS sidecars of their chart pods.

The kind integration jobs in ``.github/workflows/integration-tests.yml`` run
``_chart_tls_proxy_sidecar``, ``_mlflow_allowed_hosts``,
``_opencost_chart_values`` and ``_mlflow_chart_values`` from this file's
source, with only this module's literal constants defined. Those functions
must keep to such constants, or the jobs must change with them.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from typing import Any

import yaml

from gco.argocd_config import argocd_chart_values
from gco.config.config_loader import prometheus_retention_size, read_block_flag
from gco.slurm_config import SLURM_CLUSTER_CHART_NAME, slurm_chart_values
from gco.stacks.regional.base import RegionalStackBase
from gco.stacks.regional.eks_addons import EksAddonsMixin

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``HelmValuesMixin._get_volcano_image_mirror_config`` -> ``diagrams/code_diagrams/gco/stacks/regional/helm_values.HelmValuesMixin__get_volcano_image_mirror_config.html``
#     (PNG: ``diagrams/code_diagrams/gco/stacks/regional/helm_values.HelmValuesMixin__get_volcano_image_mirror_config.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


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


#: CDK context key that force-enables optional Helm charts for one deploy
#: without editing cdk.json (comma-separated cdk.json helm-block key names,
#: e.g. ``--context helm_enabled_overrides=yunikorn,slurm``). The live release
#: validation harness uses this to exercise off-by-default schedulers against
#: an otherwise pristine checkout; it is equally useful for trying one
#: scheduler ahead of a config change. Overrides can only ENABLE — a chart
#: disabled by an operator stays disabled unless named here.
_HELM_OVERRIDE_CONTEXT_KEY = "helm_enabled_overrides"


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


class HelmValuesMixin(RegionalStackBase):
    """The enabled Helm charts and the per-chart value overrides the installer applies."""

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
          retention and the size limit derived from its volume, the gp3
          ``storageClassName``, the GPU/Neuron/EFA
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

        Sizes/retention come from ``cluster_observability`` in ``cdk.json``.
        Prometheus also gets a size limit, ``retentionSize``, of 80% of its
        volume (:func:`gco.config.config_loader.prometheus_retention_size`):
        with only the time limit, a large cluster filled the volume before
        ``retention`` passed and Prometheus then failed its writes. Both
        limits apply, and whichever is reached first deletes the oldest
        blocks, so more history needs a larger ``persistence_size``. The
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
                        "retentionSize": prometheus_retention_size(
                            obs["prometheus"]["persistence_size"]
                        ),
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
                    "tolerations": EksAddonsMixin._ADDON_NODE_TOLERATIONS,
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
