"""
The network posture pinned to `03-network-policies.yaml`: default-deny ingress
in `gco-system`/`gco-jobs`/`gco-inference`, every platform Deployment admitted
on exactly the TLS port its sidecar serves by a source-less rule (8443 API
sidecars, 9443 for the inference monitor's metrics sidecar matching the
PodMonitor, with the plaintext listeners on pod loopback), DNS on 53 to any
resolver in all three namespaces (Auto Mode node-local DNS), `gco-jobs`
same-namespace allow + HTTPS-anywhere + in-VPC `vpc_endpoint_cidrs` egress with
no other all-pods Egress isolator, the retired VPC-endpoint-only and Ray-only
rules gone and in the applier's legacy sweep, the `gco-inference` proxy-only
isolation on the model pods' TLS sidecar port 8443 (no cross-namespace rule
reaches any other model port), a NetworkPolicy evaluator over every shipped
policy (and the inference monitor's copies of its four rules) proving each
Service the monitor renders (classic, canary, prefill, decode, PD proxy, store,
Mooncake master) admits exactly its documented clients, the model servers' own
ports only other model pods, and any other `gco-inference` pod nobody, the
`06-network-policy-controller.yaml` enforcement ConfigMap (both documented
keys, rendered by the regional stack, applied by kind CI), and the
`{{VPC_ENDPOINT_CIDR_BLOCKS}}` substitution replay.

``lambda/kubectl-applier-simple/manifests/03-network-policies.yaml`` is the
single source of truth for three namespaces:

- ``gco-system``: default-deny ingress; every platform Deployment is admitted
  on exactly the TLS port its sidecar serves (8443 for the TLS proxy sidecars
  the ALB targets, 9443 for the inference monitor's metrics sidecar) while the
  plaintext listeners stay on pod loopback; egress is DNS + HTTPS plus the
  proxy's TLS path into ``gco-inference``.
- ``gco-jobs``: default-deny ingress from other namespaces, everything allowed
  between job pods, egress DNS + HTTPS anywhere + the in-VPC ranges from
  ``vpc_endpoint_cidrs`` on any port.
- ``gco-inference``: default-deny ingress; model pods reachable only from
  each other and from the authenticated proxy, which may use only their TLS
  sidecar's 8443, the Mooncake master only from model pods, any other pod from
  nobody; egress DNS + HTTPS.

The rules that make it real on EKS Auto Mode live in
``06-network-policy-controller.yaml`` (the enforcement ConfigMap, rendered from
``eks_cluster.network_policy_enforcement``). These tests replay the
``{{VPC_ENDPOINT_CIDR_BLOCKS}}`` substitution the regional stack performs so
they parse the same YAML the applier would.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from kubernetes import client

MANIFESTS_DIR = Path("lambda/kubectl-applier-simple/manifests")
NETPOL_MANIFEST_PATH = MANIFESTS_DIR / "03-network-policies.yaml"
CONTROLLER_MANIFEST_PATH = MANIFESTS_DIR / "06-network-policy-controller.yaml"

# Placeholder as used by kubectl-applier Lambda substitution (see regional_stack.py).
CIDR_PLACEHOLDER = "{{VPC_ENDPOINT_CIDR_BLOCKS}}"

#: gco-system Deployments and the ports the kubelet probes / other pods call.
#: The ScaledJob (queue-processor) has no listener and needs no ingress rule.
PLATFORM_INGRESS_PORTS = {
    "health-monitor": {8443},
    "manifest-processor": {8443},
    "inference-proxy": {8443},
    "inference-monitor": {9443},
}


def _render_cidr_block_substitution(cidrs: list[str]) -> str:
    """
    Replicates the substitution logic from gco/stacks/regional_stack.py so the
    test exercises the same string transformation performed at deploy time.

    The placeholder sits at 8-space indentation in the manifest, so the first
    entry needs no leading indent (the manifest provides it) and subsequent
    entries are indented 8 spaces to align.
    """
    lines = []
    for i, cidr in enumerate(cidrs):
        prefix = "" if i == 0 else "        "
        lines.append(f'{prefix}- ipBlock:\n            cidr: "{cidr}"')
    return "\n".join(lines)


def _substitute_and_load(raw: str, cidrs: list[str]) -> list[dict]:
    """Substitute the CIDR placeholder and parse the resulting YAML."""
    substituted = raw.replace(CIDR_PLACEHOLDER, _render_cidr_block_substitution(cidrs))
    docs = list(yaml.safe_load_all(substituted))
    return [d for d in docs if d is not None]


def _stubbed_documents(path: Path) -> list[dict]:
    """Parse any manifest with every remaining placeholder replaced by a literal."""
    text = re.sub(r"\{\{[A-Z0-9_]+\}\}", "placeholder", path.read_text(encoding="utf-8"))
    return [doc for doc in yaml.safe_load_all(text) if isinstance(doc, dict)]


@pytest.fixture(scope="module")
def raw_manifest() -> str:
    """Load the raw manifest (with the unsubstituted placeholder)."""
    return NETPOL_MANIFEST_PATH.read_text()


@pytest.fixture(scope="module")
def netpol_docs(raw_manifest) -> list[dict]:
    """Parse the manifest after substituting a sample CIDR value."""
    return _substitute_and_load(raw_manifest, ["10.0.0.0/16"])


def _find_netpol(docs, name: str, namespace: str):
    """Find a NetworkPolicy document by name and namespace."""
    for d in docs:
        if (
            d.get("kind") == "NetworkPolicy"
            and d["metadata"]["name"] == name
            and d["metadata"]["namespace"] == namespace
        ):
            return d
    return None


def _policies_in(docs, namespace: str) -> list[dict]:
    return [
        d
        for d in docs
        if d.get("kind") == "NetworkPolicy" and d["metadata"]["namespace"] == namespace
    ]


def _get_port_protocols(rule: dict) -> set[tuple[str, int]]:
    """Return the set of (protocol, port) tuples referenced by a rule."""
    result = set()
    for port in rule.get("ports", []):
        proto = port.get("protocol", "TCP")
        port_num = port.get("port")
        if port_num is not None:
            result.add((proto, port_num))
    return result


def _selects(policy: dict, labels: dict[str, str]) -> bool:
    """Whether ``policy.spec.podSelector`` matches a pod carrying ``labels``."""
    selector = policy["spec"].get("podSelector") or {}
    wanted = selector.get("matchLabels") or {}
    return all(labels.get(key) == value for key, value in wanted.items())


def _ingress_rules_selecting(docs, namespace: str, labels: dict[str, str]) -> list[dict]:
    rules: list[dict] = []
    for policy in _policies_in(docs, namespace):
        if "Ingress" not in policy["spec"].get("policyTypes", []):
            continue
        if _selects(policy, labels):
            rules.extend(policy["spec"].get("ingress") or [])
    return rules


# ─── Default Deny Ingress ──────────────────────────────────────────


GCO_NAMESPACES = ["gco-system", "gco-jobs", "gco-inference"]


class TestDefaultDenyIngress:
    """Verify default-deny-ingress is present in every namespace GCO owns."""

    @pytest.mark.parametrize("namespace", GCO_NAMESPACES)
    def test_default_deny_ingress_exists(self, netpol_docs, namespace):
        policy = _find_netpol(netpol_docs, "default-deny-ingress", namespace)
        assert policy is not None, f"default-deny-ingress NetworkPolicy must exist in {namespace}"

    @pytest.mark.parametrize("namespace", GCO_NAMESPACES)
    def test_default_deny_ingress_selects_all_pods(self, netpol_docs, namespace):
        """An empty podSelector `{}` selects every pod in the namespace."""
        policy = _find_netpol(netpol_docs, "default-deny-ingress", namespace)
        assert policy["spec"].get("podSelector") == {}

    @pytest.mark.parametrize("namespace", GCO_NAMESPACES)
    def test_default_deny_ingress_has_ingress_type_and_no_rules(self, netpol_docs, namespace):
        """No ingress rules + policyTypes containing Ingress == default deny."""
        policy = _find_netpol(netpol_docs, "default-deny-ingress", namespace)
        assert "Ingress" in policy["spec"]["policyTypes"]
        # Default-deny = no `ingress:` key at all, or empty list
        assert not policy["spec"].get("ingress")


# ─── gco-system: every platform workload is reachable on its port ──


class TestPlatformIngress:
    """Each gco-system Deployment is admitted on exactly the port it serves."""

    @pytest.mark.parametrize(("app", "ports"), sorted(PLATFORM_INGRESS_PORTS.items()))
    def test_each_platform_workload_has_a_port_scoped_ingress_allow(self, netpol_docs, app, ports):
        rules = _ingress_rules_selecting(netpol_docs, "gco-system", {"app": app, "project": "gco"})
        assert rules, f"{app}: default-deny ingress with no allow rule — unreachable"
        allowed = set()
        for rule in rules:
            allowed |= {port for _proto, port in _get_port_protocols(rule)}
        assert allowed == ports, f"{app}: allowed ports {allowed} != served ports {ports}"

    @pytest.mark.parametrize(("app", "ports"), sorted(PLATFORM_INGRESS_PORTS.items()))
    def test_probed_port_rules_admit_any_source(self, netpol_docs, app, ports):
        """Port only, no ``from``: the ALB is not a pod and neither is the kubelet.

        The kubelet's probes arrive from the node's host network, which no
        pod or namespace selector can name (post-helm-mlflow-network.yaml
        documents the live incident behind this).
        """
        for rule in _ingress_rules_selecting(netpol_docs, "gco-system", {"app": app}):
            assert "from" not in rule, f"{app}: rule {rule} names sources on a probed port"

    def test_no_platform_workload_admits_an_unrelated_port(self, netpol_docs):
        """No gco-system ingress rule opens a port nobody serves."""
        served = set().union(*PLATFORM_INGRESS_PORTS.values())
        for policy in _policies_in(netpol_docs, "gco-system"):
            for rule in policy["spec"].get("ingress") or []:
                for _proto, port in _get_port_protocols(rule):
                    assert port in served, f"{policy['metadata']['name']} opens unserved {port}"

    def test_inference_monitor_metrics_port_matches_the_scrape_and_probes(self):
        """The 9443 rule covers the TLS scrape and the sidecar's kubelet probes.

        The plaintext metrics listener binds pod loopback and is probed from
        inside the container, so no rule needs to (or may) admit 9090.
        """
        deployment = next(
            doc
            for doc in _stubbed_documents(MANIFESTS_DIR / "32-inference-monitor.yaml")
            if doc["kind"] == "Deployment"
        )
        containers = {
            container["name"]: container
            for container in deployment["spec"]["template"]["spec"]["containers"]
        }
        assert set(containers) == {"inference-monitor", "metrics-tls-proxy"}
        monitor, sidecar = containers["inference-monitor"], containers["metrics-tls-proxy"]

        monitor_env = {item["name"]: item.get("value") for item in monitor["env"]}
        assert monitor_env["METRICS_HOST"] == "127.0.0.1"
        assert monitor_env["METRICS_PORT"] == "9090"
        assert {port["name"]: port["containerPort"] for port in monitor["ports"]} == {
            "metrics": 9090
        }
        for probe in ("startupProbe", "livenessProbe", "readinessProbe"):
            source = monitor[probe]["exec"]["command"][-1]
            assert "socket.create_connection(('127.0.0.1',9090),3)" in source
            assert "GET /metrics " in source

        sidecar_ports = {port["name"]: port["containerPort"] for port in sidecar["ports"]}
        assert sidecar_ports == {"https-metrics": 9443}
        sidecar_env = {item["name"]: item.get("value") for item in sidecar["env"]}
        assert sidecar_env["TLS_PROXY_PORT"] == "9443"
        assert sidecar_env["TLS_PROXY_UPSTREAM_PORT"] == monitor_env["METRICS_PORT"]
        for probe in ("startupProbe", "livenessProbe"):
            assert sidecar[probe]["tcpSocket"] == {"port": "https-metrics"}
        assert sidecar["readinessProbe"]["httpGet"] == {
            "path": "/metrics",
            "port": "https-metrics",
            "scheme": "HTTPS",
        }

        monitors = [
            doc
            for doc in _stubbed_documents(
                MANIFESTS_DIR / "post-helm-monitoring-servicemonitors.yaml"
            )
            if doc["kind"] == "PodMonitor"
            and doc["spec"]["selector"]["matchLabels"] == {"app": "inference-monitor"}
        ]
        endpoints = [monitor["spec"]["podMetricsEndpoints"][0] for monitor in monitors]
        assert [(e["port"], e["scheme"]) for e in endpoints] == [("https-metrics", "https")]
        assert PLATFORM_INGRESS_PORTS["inference-monitor"] == {sidecar_ports["https-metrics"]}

    def test_scraped_tls_ports_are_the_alb_ports(self):
        """The three HTTPS PodMonitors scrape the same 8443 the ALB rules open."""
        monitors = [
            doc
            for doc in _stubbed_documents(
                MANIFESTS_DIR / "post-helm-monitoring-servicemonitors.yaml"
            )
            if doc["kind"] == "PodMonitor"
            and doc["spec"]["podMetricsEndpoints"][0]["port"] == "https"
        ]
        scraped = {monitor["spec"]["selector"]["matchLabels"]["app"] for monitor in monitors}
        assert scraped == {"health-monitor", "manifest-processor", "inference-proxy"}
        for app in scraped:
            assert PLATFORM_INGRESS_PORTS[app] == {8443}


# ─── gco-system egress ─────────────────────────────────────────────


class TestPlatformEgress:
    def test_platform_pods_may_reach_https(self, netpol_docs):
        policy = _find_netpol(netpol_docs, "allow-aws-api-egress", "gco-system")
        assert policy is not None
        assert policy["spec"]["podSelector"] == {"matchLabels": {"project": "gco"}}
        assert policy["spec"]["policyTypes"] == ["Egress"]
        assert policy["spec"]["egress"] == [{"ports": [{"protocol": "TCP", "port": 443}]}]

    def test_every_platform_pod_template_carries_the_egress_label(self):
        """A platform pod without project=gco would be cut off from AWS."""
        for filename in (
            "30-health-monitor.yaml",
            "31-manifest-processor.yaml",
            "32-inference-monitor.yaml",
            "33-inference-proxy.yaml",
            "34-cost-monitor.yaml",
            "post-helm-sqs-consumer.yaml",
        ):
            for doc in _stubbed_documents(MANIFESTS_DIR / filename):
                if doc["kind"] == "Deployment":
                    labels = doc["spec"]["template"]["metadata"]["labels"]
                elif doc["kind"] == "ScaledJob":
                    labels = doc["spec"]["jobTargetRef"]["template"]["metadata"]["labels"]
                else:
                    continue
                assert labels.get("project") == "gco", f"{filename}: {doc['metadata']['name']}"


# ─── DNS everywhere ────────────────────────────────────────────────


class TestDnsEgress:
    """DNS on UDP/TCP 53 to any resolver in every GCO namespace.

    EKS Auto Mode answers cluster DNS from a per-node system service, not from
    CoreDNS pods in kube-system, so a namespace-selected rule would match no
    destination there and break name resolution the moment enforcement is on.
    """

    @pytest.mark.parametrize("namespace", ["gco-system", "gco-jobs", "gco-inference"])
    def test_allow_dns_policy_exists_and_selects_all_pods(self, netpol_docs, namespace):
        policy = _find_netpol(netpol_docs, "allow-dns", namespace)
        assert policy is not None, f"{namespace} must have an allow-dns NetworkPolicy"
        assert policy["spec"]["podSelector"] == {}
        assert policy["spec"]["policyTypes"] == ["Egress"]

    @pytest.mark.parametrize("namespace", ["gco-system", "gco-jobs", "gco-inference"])
    def test_dns_policy_allows_udp_and_tcp_53_to_any_destination(self, netpol_docs, namespace):
        policy = _find_netpol(netpol_docs, "allow-dns", namespace)
        (rule,) = policy["spec"]["egress"]
        assert "to" not in rule, f"{namespace}: DNS rule must not be bound to a resolver location"
        assert _get_port_protocols(rule) == {("UDP", 53), ("TCP", 53)}


# ─── EKS Pod Identity Agent everywhere ─────────────────────────────


class TestPodIdentityAgentEgress:
    """Plain HTTP to the node's Pod Identity Agent in every GCO namespace.

    The cluster injects ``AWS_CONTAINER_CREDENTIALS_FULL_URI=
    http://169.254.170.23/v1/credentials`` into every pod whose service account
    has a Pod Identity association, and the SDK's container credential
    provider dials that link-local address on port 80. Neither the HTTPS rules
    nor the in-VPC range covers it, so an egress-isolated namespace without
    this rule cuts every Pod-Identity-only pod off from AWS on its first call
    — which is exactly how the shared-bucket upload examples failed live.
    """

    AGENT_RULE = {
        "to": [{"ipBlock": {"cidr": "169.254.170.23/32"}}],
        "ports": [{"protocol": "TCP", "port": 80}],
    }

    @pytest.mark.parametrize("namespace", ["gco-system", "gco-jobs", "gco-inference"])
    def test_agent_rule_admits_exactly_the_link_local_endpoint(self, netpol_docs, namespace):
        policy = _find_netpol(netpol_docs, "allow-pod-identity-agent", namespace)
        assert policy is not None, f"{namespace} must have an allow-pod-identity-agent policy"
        assert policy["spec"]["policyTypes"] == ["Egress"]
        assert policy["spec"]["egress"] == [self.AGENT_RULE]

    @pytest.mark.parametrize("namespace", ["gco-jobs", "gco-inference"])
    def test_workload_namespaces_admit_every_pod(self, netpol_docs, namespace):
        """gco-service-account pods carry whatever labels the user chose."""
        policy = _find_netpol(netpol_docs, "allow-pod-identity-agent", namespace)
        assert policy["spec"]["podSelector"] == {}

    def test_platform_namespace_selects_the_same_pods_as_the_aws_api_rule(self, netpol_docs):
        """Credentials are only useful to the pods that hold an association."""
        policy = _find_netpol(netpol_docs, "allow-pod-identity-agent", "gco-system")
        api_policy = _find_netpol(netpol_docs, "allow-aws-api-egress", "gco-system")
        assert policy["spec"]["podSelector"] == api_policy["spec"]["podSelector"]
        assert policy["spec"]["podSelector"] == {"matchLabels": {"project": "gco"}}


# ─── gco-jobs ──────────────────────────────────────────────────────


class TestJobNamespacePosture:
    """default-deny from outside, everything inside, DNS + HTTPS + in-VPC out."""

    #: Every Egress-type policy allowed to select ALL gco-jobs pods. Any other
    #: all-pods Egress policy would silently narrow what jobs may reach (the
    #: rules union, but every selected pod is isolated to that union).
    EXPECTED_ALL_PODS_EGRESS = {
        "allow-same-namespace",
        "allow-dns",
        "allow-https-egress",
        "allow-pod-identity-agent",
        "allow-vpc-egress",
    }

    def test_same_namespace_traffic_is_allowed_both_ways(self, netpol_docs):
        policy = _find_netpol(netpol_docs, "allow-same-namespace", "gco-jobs")
        assert policy is not None
        assert policy["spec"]["podSelector"] == {}
        assert sorted(policy["spec"]["policyTypes"]) == ["Egress", "Ingress"]
        # A bare podSelector peer is "pods in this namespace"; no ports means
        # every port and protocol (frameworks pick theirs dynamically).
        assert policy["spec"]["ingress"] == [{"from": [{"podSelector": {}}]}]
        assert policy["spec"]["egress"] == [{"to": [{"podSelector": {}}]}]

    def test_https_egress_is_allowed_to_any_destination(self, netpol_docs):
        """S3, DynamoDB, ECR, CloudWatch, Bedrock, hubs and package indexes: 443."""
        policy = _find_netpol(netpol_docs, "allow-https-egress", "gco-jobs")
        assert policy is not None
        assert policy["spec"]["podSelector"] == {}
        assert policy["spec"]["egress"] == [{"ports": [{"protocol": "TCP", "port": 443}]}]

    def test_in_vpc_egress_is_allowed_on_any_port(self, netpol_docs):
        """Valkey, Aurora, EFS/FSx targets and VPC endpoints sit in the VPC ranges."""
        policy = _find_netpol(netpol_docs, "allow-vpc-egress", "gco-jobs")
        assert policy is not None
        assert policy["spec"]["podSelector"] == {}
        (rule,) = policy["spec"]["egress"]
        assert "ports" not in rule
        assert rule["to"] == [{"ipBlock": {"cidr": "10.0.0.0/16"}}]

    def test_no_other_policy_isolates_every_job_pod_on_egress(self, netpol_docs):
        all_pods_egress = {
            policy["metadata"]["name"]
            for policy in _policies_in(netpol_docs, "gco-jobs")
            if "Egress" in policy["spec"].get("policyTypes", [])
            and policy["spec"].get("podSelector") == {}
        }
        assert all_pods_egress == self.EXPECTED_ALL_PODS_EGRESS

    def test_no_job_ingress_rule_admits_other_namespaces(self, netpol_docs):
        """Cross-namespace sources need an operator rule.

        The only one shipped here is the KubeRay operator's, pinned below;
        every other ingress peer must stay inside the namespace.
        """
        for policy in _policies_in(netpol_docs, "gco-jobs"):
            if policy["metadata"]["name"] == "allow-kuberay-operator-to-ray-head":
                continue
            for rule in policy["spec"].get("ingress") or []:
                for peer in rule.get("from", []):
                    assert "namespaceSelector" not in peer, policy["metadata"]["name"]
                    assert "ipBlock" not in peer, policy["metadata"]["name"]

    def test_the_kuberay_operator_reaches_ray_heads_on_the_dashboard_port_only(self, netpol_docs):
        """RayJob and RayService are driven through the head's dashboard API.

        The operator polls job status and Serve health from its own pod in the
        namespace ``charts.yaml`` installs it into, so the default-deny needs
        exactly that namespace admitted to head pods on 8265 and nothing else.
        """
        charts = yaml.safe_load(
            (MANIFESTS_DIR.parent.parent / "helm-installer" / "charts.yaml").read_text(
                encoding="utf-8"
            )
        )
        operator_namespace = charts["charts"]["kuberay-operator"]["namespace"]
        policy = _find_netpol(netpol_docs, "allow-kuberay-operator-to-ray-head", "gco-jobs")
        assert policy is not None
        assert policy["spec"]["podSelector"] == {"matchLabels": {"ray.io/node-type": "head"}}
        assert policy["spec"]["policyTypes"] == ["Ingress"]
        (rule,) = policy["spec"]["ingress"]
        assert rule["from"] == [
            {
                "namespaceSelector": {
                    "matchLabels": {"kubernetes.io/metadata.name": operator_namespace}
                }
            }
        ]
        assert rule["ports"] == [{"protocol": "TCP", "port": 8265}]

    @pytest.mark.parametrize("name", ["allow-vpc-endpoint-egress", "allow-ray-cluster-internal"])
    def test_retired_job_policies_are_gone_and_swept(self, netpol_docs, name):
        """The VPC-CIDR-only HTTPS rule and the Ray-only rule are subsumed.

        Neither is shipped any more, and the applier's legacy sweep removes
        them from upgraded clusters so the live set equals the shipped one.
        """
        assert _find_netpol(netpol_docs, name, "gco-jobs") is None
        handler = (MANIFESTS_DIR.parent / "handler.py").read_text(encoding="utf-8")
        assert f'("networking.k8s.io/v1", "NetworkPolicy", "gco-jobs", "{name}")' in handler

    def test_the_slinky_operator_is_admitted_to_the_rest_api_from_its_own_namespace(self):
        """The Slurm operator reconciles NodeSets through slurmrestd.

        It runs in the namespace ``charts.yaml`` installs it into, so the
        gco-jobs default-deny must carry an ingress rule for exactly that
        namespace on the REST port; the first live run with enforcement on
        found every NodeSet reconcile timing out against slurmrestd:6820 and
        every Slurm job stuck in PENDING. The namespace in the rule must be
        the one the chart is installed into.
        """
        charts = yaml.safe_load(
            (MANIFESTS_DIR.parent.parent / "helm-installer" / "charts.yaml").read_text(
                encoding="utf-8"
            )
        )
        operator_namespace = charts["charts"]["slinky-slurm-operator"]["namespace"]
        slurm_docs = _stubbed_documents(MANIFESTS_DIR / "post-helm-slurm-network.yaml")
        policy = _find_netpol(slurm_docs, "allow-slurm-operator-to-restapi", "gco-jobs")
        assert policy is not None
        assert policy["spec"]["podSelector"] == {
            "matchLabels": {"app.kubernetes.io/part-of": "slurm"}
        }
        assert policy["spec"]["policyTypes"] == ["Ingress"]
        (rule,) = policy["spec"]["ingress"]
        assert rule["from"] == [
            {
                "namespaceSelector": {
                    "matchLabels": {"kubernetes.io/metadata.name": operator_namespace}
                }
            }
        ]
        assert rule["ports"] == [{"protocol": "TCP", "port": 6820}]
        assert charts["charts"]["slinky-slurm"]["namespace"] == "gco-jobs"


# ─── gco-inference ─────────────────────────────────────────────────


class TestInferenceNamespacePosture:
    def test_model_pods_may_reach_https(self, netpol_docs):
        policy = _find_netpol(netpol_docs, "allow-https-egress", "gco-inference")
        assert policy is not None
        assert policy["spec"]["podSelector"] == {}
        assert policy["spec"]["egress"] == [{"ports": [{"protocol": "TCP", "port": 443}]}]

    def test_alb_ingress_targets_only_inference_proxy(self, netpol_docs):
        policy = _find_netpol(netpol_docs, "allow-alb-to-inference-proxy", "gco-system")
        assert policy is not None
        assert policy["spec"]["podSelector"] == {"matchLabels": {"app": "inference-proxy"}}

    def test_cross_namespace_egress_selects_only_inference_proxy(self, netpol_docs):
        policy = _find_netpol(netpol_docs, "allow-inference-proxy-to-inference", "gco-system")
        assert policy is not None
        assert policy["spec"]["podSelector"] == {"matchLabels": {"app": "inference-proxy"}}
        (rule,) = policy["spec"]["egress"]
        assert rule["to"] == [
            {
                "namespaceSelector": {
                    "matchLabels": {"kubernetes.io/metadata.name": "gco-inference"}
                },
                "podSelector": {"matchLabels": {"gco.io/type": "inference"}},
            }
        ]
        # Only the model pods' TLS sidecar port: the Service port and the
        # sidecar's container port are both 8443, so the rule holds on either
        # side of kube-proxy's DNAT.
        assert rule["ports"] == [{"protocol": "TCP", "port": 8443}]

    def test_model_ingress_accepts_only_inference_proxy(self, netpol_docs):
        policy = _find_netpol(netpol_docs, "allow-inference-proxy-ingress", "gco-inference")
        assert policy is not None
        assert policy["spec"]["podSelector"] == {"matchLabels": {"gco.io/type": "inference"}}
        (rule,) = policy["spec"]["ingress"]
        assert rule["from"] == [
            {
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "gco-system"}},
                "podSelector": {"matchLabels": {"app": "inference-proxy"}},
            }
        ]
        # The model servers' plaintext ports are never reachable from gco-system.
        assert rule["ports"] == [{"protocol": "TCP", "port": 8443}]

    def test_no_cross_namespace_rule_reaches_model_pods_on_any_other_port(self, netpol_docs):
        """Only same-namespace peers (PD proxy, KV transfer) may use other ports."""
        for policy in _policies_in(netpol_docs, "gco-inference"):
            for rule in policy["spec"].get("ingress") or []:
                if any("namespaceSelector" in peer for peer in rule.get("from", [])):
                    assert _get_port_protocols(rule) == {("TCP", 8443)}, policy["metadata"]

    @pytest.mark.parametrize(
        ("policy_name", "namespace"),
        [
            ("allow-inference-proxy-to-inference", "gco-system"),
            ("allow-inference-internal", "gco-inference"),
        ],
    )
    def test_inference_service_selectors_satisfy_the_egress_peers(
        self, netpol_docs, policy_name, namespace
    ):
        """The Services the monitor creates are reachable through these rules.

        The VPC CNI evaluates egress before kube-proxy's DNAT, and the network
        policy controller admits a Service's ClusterIP only when the Service's
        ``spec.selector`` matches the rule's peer ``podSelector``. Every
        inference Service selector must therefore carry every label the
        inference-pod peers select on; the first enforced live run found the
        proxy timing out against a healthy endpoint when it did not.
        """
        from gco.services.inference_monitor import (
            PD_PROXY_ROLE_LABEL,
            _inference_service_selector,
        )

        policy = _find_netpol(netpol_docs, policy_name, namespace)
        assert policy is not None
        inference_peers = [
            peer["podSelector"]["matchLabels"]
            for rule in policy["spec"]["egress"]
            for peer in rule["to"]
            if peer.get("podSelector", {}).get("matchLabels", {}).get("gco.io/type")
        ]
        assert inference_peers, "the rule must have an inference-pod peer"
        for selector in (
            _inference_service_selector("endpoint"),
            _inference_service_selector("endpoint-prefill"),
            _inference_service_selector("endpoint-proxy", **{"gco.io/role": PD_PROXY_ROLE_LABEL}),
        ):
            for peer_labels in inference_peers:
                assert peer_labels.items() <= selector.items(), (peer_labels, selector)


# ─── gco-inference: who reaches what ───────────────────────────────
#
# The checks above pin individual rules. The ones below evaluate the posture as
# a whole: every NetworkPolicy GCO ships (all manifests, placeholders rendered)
# decides each flow the way the NetworkPolicy API does, with the source's egress
# and the destination's ingress both required, against the Services and pods
# the inference monitor really renders.

#: The rendered vpc_endpoint_cidrs default. VPC CNI pod IPs come from the VPC,
#: so pods and non-pod addresses (the ALB, other nodes, peered hosts) alike fall
#: inside it.
_VPC_CIDR = "10.0.0.0/16"
_POD_IP = "10.0.1.10"
_NON_POD_IP = "10.0.42.42"
_INFERENCE_NS = "gco-inference"


@dataclass
class _Endpoint:
    """One end of a flow: a pod (namespace + labels + ports) or a bare address."""

    name: str
    namespace: str | None
    labels: dict[str, str] = field(default_factory=dict)
    ports: dict[str, int] = field(default_factory=dict)
    ip: str = _POD_IP


def _all_shipped_network_policies() -> list[dict]:
    """Every NetworkPolicy in the manifest directory, rendered like the applier does."""
    policies: list[dict] = []
    for path in sorted(MANIFESTS_DIR.glob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        if "kind: NetworkPolicy" not in text:
            continue
        text = text.replace(CIDR_PLACEHOLDER, _render_cidr_block_substitution([_VPC_CIDR]))
        text = text.replace("{{PCS_RESTAPI_CIDR}}", _VPC_CIDR)
        text = re.sub(r"\{\{[A-Z0-9_]+\}\}", "placeholder", text)
        policies.extend(
            doc
            for doc in yaml.safe_load_all(text)
            if isinstance(doc, dict) and doc.get("kind") == "NetworkPolicy"
        )
    return policies


def _namespace_labels(namespace: str) -> dict[str, str]:
    labels = {"kubernetes.io/metadata.name": namespace}
    for doc in _stubbed_documents(MANIFESTS_DIR / "00-namespaces.yaml"):
        if doc["kind"] == "Namespace" and doc["metadata"]["name"] == namespace:
            labels.update(doc["metadata"].get("labels") or {})
    return labels


def _selector_matches(selector: dict | None, labels: dict[str, str]) -> bool:
    selector = selector or {}
    assert set(selector) <= {"matchLabels"}, f"evaluator does not model {selector}"
    return all(
        labels.get(key) == value for key, value in (selector.get("matchLabels") or {}).items()
    )


def _peer_matches(peer: dict, policy_namespace: str, endpoint: _Endpoint) -> bool:
    assert set(peer) <= {"podSelector", "namespaceSelector", "ipBlock"}, peer
    if "ipBlock" in peer:
        block = peer["ipBlock"]
        address = ipaddress.ip_address(endpoint.ip)
        excluded = any(address in ipaddress.ip_network(cidr) for cidr in block.get("except", []))
        return address in ipaddress.ip_network(block["cidr"]) and not excluded
    if endpoint.namespace is None:
        return False
    if "namespaceSelector" in peer:
        namespace_ok = _selector_matches(
            peer["namespaceSelector"], _namespace_labels(endpoint.namespace)
        )
    else:
        namespace_ok = endpoint.namespace == policy_namespace
    return namespace_ok and _selector_matches(peer.get("podSelector"), endpoint.labels)


def _port_matches(rule: dict, destination: _Endpoint, port: int) -> bool:
    entries = rule.get("ports")
    if not entries:
        return True
    for entry in entries:
        if entry.get("protocol", "TCP") != "TCP":
            continue
        first = entry.get("port")
        if first is None:
            return True
        if isinstance(first, str):
            first = destination.ports.get(first)
        if first is not None and first <= port <= entry.get("endPort", first):
            return True
    return False


def _direction_allows(
    policies: list[dict],
    direction: str,
    subject: _Endpoint,
    peer: _Endpoint,
    destination: _Endpoint,
    port: int,
) -> bool:
    """One half of a flow: ``subject``'s policies for ``direction`` admit ``peer``."""
    rules_key, peers_key = ("ingress", "from") if direction == "Ingress" else ("egress", "to")
    isolated = False
    for policy in policies:
        if policy["metadata"]["namespace"] != subject.namespace:
            continue
        spec = policy["spec"]
        types = spec.get("policyTypes") or ["Ingress"] + (["Egress"] if "egress" in spec else [])
        if direction not in types or not _selector_matches(spec.get("podSelector"), subject.labels):
            continue
        isolated = True
        for rule in spec.get(rules_key) or []:
            peers = rule.get(peers_key)
            peer_ok = not peers or any(
                _peer_matches(candidate, subject.namespace, peer) for candidate in peers
            )
            if peer_ok and _port_matches(rule, destination, port):
                return True
    return not isolated


def _admits(policies: list[dict], source: _Endpoint, destination: _Endpoint, port: int) -> bool:
    """Whether ``source`` may open a TCP connection to ``destination`` on ``port``."""
    if source.namespace is not None and not _direction_allows(
        policies, "Egress", source, destination, destination, port
    ):
        return False
    return destination.namespace is None or _direction_allows(
        policies, "Ingress", destination, source, destination, port
    )


def _pod_endpoint(name: str, namespace: str, template: client.V1PodTemplateSpec) -> _Endpoint:
    ports = {
        port.name: port.container_port
        for container in template.spec.containers
        for port in container.ports or []
        if port.name
    }
    numbered = {
        f"{container.name}:{port.container_port}": port.container_port
        for container in template.spec.containers
        for port in container.ports or []
    }
    return _Endpoint(name, namespace, dict(template.metadata.labels), {**numbered, **ports})


def _manifest_pod_template_labels(filename: str) -> list[tuple[str, dict[str, str]]]:
    """``(name, pod template labels)`` for each workload a manifest ships."""
    found = []
    for doc in _stubbed_documents(MANIFESTS_DIR / filename):
        if doc["kind"] == "Deployment":
            found.append((doc["metadata"]["name"], doc["spec"]["template"]["metadata"]["labels"]))
        elif doc["kind"] == "ScaledJob":
            template = doc["spec"]["jobTargetRef"]["template"]
            found.append((doc["metadata"]["name"], template["metadata"]["labels"]))
    return found


@dataclass
class _RenderedInference:
    """What the inference monitor creates in gco-inference, as it sends it."""

    services: list[client.V1Service]
    pods: list[_Endpoint]
    policies: list[client.V1NetworkPolicy]


def _render_inference_objects() -> _RenderedInference:
    """Drive the monitor's real create paths against mocked clients.

    One endpoint of each shape: classic with a canary, a disaggregated
    prefill/decode pair behind its PD proxy, a store endpoint, and the shared
    Mooncake master; plus the intra-namespace allow rules the monitor maintains.
    """
    from kubernetes.client.rest import ApiException

    from gco.services.inference_monitor import InferenceMonitor

    with (
        patch("gco.services.inference_monitor.config.load_incluster_config"),
        patch("gco.services.inference_monitor.client.AppsV1Api") as apps,
        patch("gco.services.inference_monitor.client.CoreV1Api") as core,
        patch("gco.services.inference_monitor.client.NetworkingV1Api") as networking,
        patch("gco.services.inference_monitor.client.AutoscalingV2Api"),
    ):
        monitor = InferenceMonitor(
            cluster_id="test-cluster",
            region="us-east-1",
            store=MagicMock(),
            namespace=_INFERENCE_NS,
            reconcile_interval=5,
        )
    monitor.apps_v1 = apps.return_value
    monitor.core_v1 = core.return_value
    monitor.networking_v1 = networking.return_value
    absent = ApiException(status=404)
    for read in (
        monitor.apps_v1.read_namespaced_deployment,
        monitor.apps_v1.read_namespaced_stateful_set,
        monitor.core_v1.read_namespaced_service,
        monitor.core_v1.read_namespaced_config_map,
        monitor.networking_v1.read_namespaced_network_policy,
    ):
        read.side_effect = absent
    monitor.core_v1.read_namespaced_secret.return_value = client.V1Secret(
        string_data={"ADMIN_API_KEY": "router-key"}
    )

    model_image = "vllm/vllm-openai:v0.6.0"
    canary = {"image": "vllm/vllm-openai:v0.7.0", "weight": 10, "replicas": 1}
    monitor._create_deployment("chat", _INFERENCE_NS, {"image": model_image, "port": 8000})
    monitor._create_service("chat", _INFERENCE_NS, {})
    monitor._reconcile_canary(
        "chat", _INFERENCE_NS, {"image": model_image, "port": 8000, "canary": canary}, canary, {}
    )
    disaggregated = {
        "image": model_image,
        "port": 8100,
        "mooncake": {
            "mode": "disaggregated",
            "transfer": {"protocol": "rdma"},
            "proxy": {"image": "vllm/vllm-openai:v0.23.0", "admin_api_key_secret": "pd-admin"},
        },
    }
    for role in ("prefill", "decode"):
        monitor._create_role_deployment("pd", _INFERENCE_NS, disaggregated, role)
        monitor._create_role_service("pd", _INFERENCE_NS, role)
    monitor._create_pd_proxy("pd", _INFERENCE_NS, disaggregated, {"lifecycle_id": "life-1"})
    store = {"image": model_image, "port": 8200, "mooncake": {"mode": "store"}}
    monitor._create_role_deployment("kv", _INFERENCE_NS, store, "single")
    monitor._create_service("kv", _INFERENCE_NS, {})
    monitor._ensure_mooncake_store(_INFERENCE_NS, {"mooncake": {"store": {"master_image": "m:v1"}}})
    monitor._ensure_intra_namespace_network_policies(_INFERENCE_NS, {})

    workloads = [
        call.args[1]
        for creator in (
            monitor.apps_v1.create_namespaced_deployment,
            monitor.apps_v1.create_namespaced_stateful_set,
        )
        for call in creator.call_args_list
    ]
    for call in monitor.core_v1.create_namespaced_service.call_args_list:
        assert call.args[0] == _INFERENCE_NS
    return _RenderedInference(
        services=[
            call.args[1] for call in monitor.core_v1.create_namespaced_service.call_args_list
        ],
        pods=[
            _pod_endpoint(workload.metadata.name, _INFERENCE_NS, workload.spec.template)
            for workload in workloads
        ],
        policies=[
            call.args[1]
            for call in monitor.networking_v1.create_namespaced_network_policy.call_args_list
        ],
    )


@pytest.fixture(scope="module")
def rendered_inference() -> _RenderedInference:
    return _render_inference_objects()


@pytest.fixture(scope="module", params=["manifest", "monitor"])
def policy_world(request, rendered_inference) -> list[dict]:
    """The shipped policies, or the same set with the monitor's copies of its four rules.

    Both writers create the four intra-namespace rules create-if-absent, so a
    cluster ends up with whichever landed first; every verdict must hold for
    either.
    """
    shipped = _all_shipped_network_policies()
    if request.param == "manifest":
        return shipped
    wire = [client.ApiClient().sanitize_for_serialization(p) for p in rendered_inference.policies]
    replaced = {(p["metadata"]["namespace"], p["metadata"]["name"]) for p in wire}
    assert len(replaced) == 4
    kept = [
        p for p in shipped if (p["metadata"]["namespace"], p["metadata"]["name"]) not in replaced
    ]
    assert len(kept) == len(shipped) - 4, "the monitor maintains rules the manifest ships"
    return kept + wire


def _candidate_sources(rendered: _RenderedInference) -> list[_Endpoint]:
    """Every client a model Service could be dialled from, documented or not."""
    platform = [
        _Endpoint(name, "gco-system", dict(labels))
        for filename in (
            "30-health-monitor.yaml",
            "31-manifest-processor.yaml",
            "32-inference-monitor.yaml",
            "33-inference-proxy.yaml",
            "34-cost-monitor.yaml",
            "post-helm-sqs-consumer.yaml",
        )
        for name, labels in _manifest_pod_template_labels(filename)
    ]
    assert {source.name for source in platform} >= {"inference-proxy", "manifest-processor"}
    spoofed = {"app": "inference-proxy", "project": "gco", "gco.io/type": "inference"}
    return [
        *platform,
        *rendered.pods,
        _Endpoint(
            "tenant-pod-in-gco-inference", _INFERENCE_NS, {"app": "tenant-api", "project": "gco"}
        ),
        _Endpoint("job-pod", "gco-jobs", {"app": "trainer"}),
        _Endpoint("job-pod-wearing-model-and-proxy-labels", "gco-jobs", dict(spoofed)),
        _Endpoint("default-pod-wearing-model-and-proxy-labels", "default", dict(spoofed)),
        _Endpoint("prometheus", "monitoring", {"app.kubernetes.io/name": "prometheus"}),
        _Endpoint("in-vpc-address", None, ip=_NON_POD_IP),
    ]


def _is_model_pod(endpoint: _Endpoint) -> bool:
    return endpoint.namespace == _INFERENCE_NS and endpoint.labels.get("gco.io/type") == "inference"


def _clients(policies, sources, destination: _Endpoint, port: int) -> set[str]:
    return {source.name for source in sources if _admits(policies, source, destination, port)}


class TestInferenceReachability:
    """Every Service the monitor creates is reachable from its documented clients only.

    docs/ARCHITECTURE.md (Network Security) documents the clients: model pods'
    Services publish only the TLS sidecar's 8443, for the authenticated
    inference proxy and the other model pods (the PD proxy dials the prefill and
    decode Services); the shared Mooncake master's RPC and metadata ports are
    for model pods. Everything else, including a pod in another namespace that
    wears the same labels and any address that is not a pod, is refused.
    """

    def test_the_monitor_renders_every_service_shape(self, rendered_inference):
        names = {service.metadata.name for service in rendered_inference.services}
        assert names == {
            "chat",
            "chat-canary",
            "pd-prefill",
            "pd-decode",
            "pd-proxy",
            "kv",
            "mooncake-master",
        }

    def test_every_service_port_admits_exactly_its_documented_clients(
        self, rendered_inference, policy_world
    ):
        sources = _candidate_sources(rendered_inference)
        model_pods = {pod.name for pod in rendered_inference.pods if _is_model_pod(pod)}
        assert model_pods == {"chat", "chat-canary", "pd-prefill", "pd-decode", "pd-proxy", "kv"}
        checked = 0
        for service in rendered_inference.services:
            selector = service.spec.selector
            backends = [
                pod for pod in rendered_inference.pods if selector.items() <= pod.labels.items()
            ]
            assert backends, f"{service.metadata.name} selects no pod the monitor creates"
            if service.metadata.name == "mooncake-master":
                expected = model_pods
            else:
                expected = model_pods | {"inference-proxy"}
            for service_port in service.spec.ports:
                for pod in backends:
                    target = pod.ports[service_port.target_port]
                    # The VPC CNI sees egress before the DNAT and ingress after
                    # it, so one rule holds on both sides only when they agree.
                    assert service_port.port == target, (service.metadata.name, service_port)
                    clients = _clients(policy_world, sources, pod, target)
                    assert clients - {pod.name} == expected - {pod.name}, (
                        service.metadata.name,
                        pod.name,
                        target,
                    )
                    checked += 1
        assert checked >= 8

    def test_model_servers_own_ports_admit_only_other_model_pods(
        self, rendered_inference, policy_world
    ):
        """The plaintext ports behind the sidecar never admit the proxy or anyone outside."""
        sources = _candidate_sources(rendered_inference)
        model_pods = {pod.name for pod in rendered_inference.pods if _is_model_pod(pod)}
        for pod in rendered_inference.pods:
            if not _is_model_pod(pod):
                continue
            for port in {number for number in pod.ports.values() if number != 8443}:
                assert _clients(policy_world, sources, pod, port) - {pod.name} == model_pods - {
                    pod.name
                }, (pod.name, port)

    @pytest.mark.parametrize("port", [8000, 8443, 50051])
    def test_any_other_pod_in_the_namespace_accepts_nothing(
        self, rendered_inference, policy_world, port
    ):
        """A pod the monitor did not label, such as a tenant's own Deployment.

        Without ``gco-inference/default-deny-ingress`` no policy selected it,
        so job pods (through their in-VPC egress), pods in unpoliced namespaces
        and in-VPC addresses all reached it on any port.
        """
        tenant = _Endpoint(
            "tenant-target",
            _INFERENCE_NS,
            {"app": "tenant-target"},
            {"http": 8000, "https": 8443, "rpc": 50051},
        )
        sources = _candidate_sources(rendered_inference)
        assert _clients(policy_world, sources, tenant, port) == set()


class TestDataServiceConfigMapsMatchEgress:
    """A namespace gets a data service's connection ConfigMap only if it can reach it.

    Valkey and Aurora are in-VPC endpoints (ENIs, not pods). The ConfigMaps
    that hand their address to workloads were published into gco-system and
    gco-inference too, whose egress (DNS, 443, the Pod Identity Agent) can
    never reach 6379 or 5432: a workload that followed the ConfigMap there
    timed out.
    """

    @pytest.mark.parametrize(
        ("filename", "name", "port"),
        [
            ("23-storage-valkey.yaml", "gco-valkey", 6379),
            ("24-storage-aurora-pgvector.yaml", "gco-aurora-pgvector", 5432),
        ],
    )
    def test_published_only_where_egress_reaches_the_service(self, filename, name, port):
        published = {
            doc["metadata"]["namespace"]
            for doc in _stubbed_documents(MANIFESTS_DIR / filename)
            if doc["kind"] == "ConfigMap" and doc["metadata"]["name"] == name
        }
        assert published, f"{filename} publishes no {name}"
        policies = _all_shipped_network_policies()
        service = _Endpoint(name, None, ip=_NON_POD_IP)
        for namespace in published:
            workload = _Endpoint("workload", namespace, {"app": "workload"})
            assert _admits(policies, workload, service, port), (namespace, name, port)
        # The documented consumers are jobs: gco-jobs keeps its copy.
        assert "gco-jobs" in published


# ─── Enforcement switch ────────────────────────────────────────────


class TestEnforcementSwitch:
    """06-network-policy-controller.yaml turns the Auto Mode controller on."""

    def test_configmap_carries_both_documented_keys(self):
        (config_map,) = [
            doc for doc in yaml.safe_load_all(CONTROLLER_MANIFEST_PATH.read_text()) if doc
        ]
        assert config_map["kind"] == "ConfigMap"
        assert config_map["metadata"] == {
            "name": "amazon-vpc-cni",
            "namespace": "kube-system",
            "labels": {"project": "gco"},
        }
        assert config_map["data"] == {
            "enable-network-policy-controller": "{{NETWORK_POLICY_ENFORCEMENT}}",
            "enable-network-policy": "{{NETWORK_POLICY_ENFORCEMENT}}",
        }

    def test_regional_stack_renders_the_switch_from_config(self):
        source = (Path("gco/stacks/regional_stack.py")).read_text(encoding="utf-8")
        assert '"{{NETWORK_POLICY_ENFORCEMENT}}"' in source
        # Read like every other eks_cluster key: with the loader's default, so a
        # partial block (test fakes, hand-written context) still renders "true".
        reader = Path("gco/stacks/regional/base.py").read_text(encoding="utf-8")
        assert 'get_eks_cluster_config().get("network_policy_enforcement", True)' in reader

    def test_kind_ci_applies_the_switch_and_the_policies(self):
        workflow = Path(".github/workflows/integration-tests.yml").read_text(encoding="utf-8")
        assert "06-network-policy-controller.yaml" in workflow
        assert "s|{{NETWORK_POLICY_ENFORCEMENT}}|true|g" in workflow
        assert "03-network-policies.yaml" in workflow


# ─── CDK Substitution Logic ─────────────────────────────────────────


class TestCdkSubstitutionLogic:
    """
    Verify the `{{VPC_ENDPOINT_CIDR_BLOCKS}}` substitution logic from
    regional_stack.py produces valid YAML when applied to the placeholder.
    """

    def test_raw_manifest_contains_placeholder(self, raw_manifest):
        """Sanity check — the raw manifest should still have the placeholder."""
        assert CIDR_PLACEHOLDER in raw_manifest, (
            "Raw manifest must contain {{VPC_ENDPOINT_CIDR_BLOCKS}} placeholder"
        )

    def test_raw_manifest_is_not_valid_yaml(self, raw_manifest):
        """
        Before substitution, the placeholder sits where a list entry should be,
        so yaml.safe_load_all should either raise or produce a document where
        the placeholder survived as a string — confirming substitution is
        required before parsing.
        """
        try:
            docs = list(yaml.safe_load_all(raw_manifest))
        except yaml.YAMLError:
            return  # Acceptable — YAML rejects the placeholder form.
        # If parse succeeded, the placeholder should appear as a raw string
        # somewhere — it should NOT parse as a structured list entry.
        flat = yaml.dump(docs)
        assert CIDR_PLACEHOLDER in flat or "VPC_ENDPOINT_CIDR_BLOCKS" in flat

    @pytest.mark.parametrize(
        "cidrs",
        [
            ["10.0.0.0/16"],
            ["10.0.0.0/16", "10.1.0.0/16"],
            ["10.0.0.0/16", "172.16.0.0/12", "192.168.0.0/16"],
        ],
    )
    def test_substitution_produces_valid_yaml(self, raw_manifest, cidrs):
        """Substituted manifest must parse cleanly as YAML."""
        docs = _substitute_and_load(raw_manifest, cidrs)
        # Sanity: we should have at least a handful of documents
        assert len(docs) > 0
        # Verify every document has a kind (no parse anomalies)
        for d in docs:
            assert "kind" in d, f"Parsed doc missing kind: {d}"

    @pytest.mark.parametrize(
        "cidrs",
        [
            ["10.0.0.0/16"],
            ["10.0.0.0/16", "172.16.0.0/12"],
            ["10.0.0.0/16", "172.16.0.0/12", "192.168.0.0/16"],
        ],
    )
    def test_substitution_injects_all_cidrs(self, raw_manifest, cidrs):
        """Every CIDR passed to the substitution must appear in the rendered policy."""
        docs = _substitute_and_load(raw_manifest, cidrs)
        policy = _find_netpol(docs, "allow-vpc-egress", "gco-jobs")
        assert policy is not None
        rendered_cidrs: set[str] = set()
        for rule in policy["spec"].get("egress", []):
            for peer in rule.get("to", []):
                ip_block = peer.get("ipBlock")
                if ip_block is not None:
                    rendered_cidrs.add(ip_block["cidr"])
        for cidr in cidrs:
            assert cidr in rendered_cidrs, (
                f"CIDR {cidr} missing from rendered allow-vpc-egress policy "
                f"(rendered: {rendered_cidrs})"
            )

    def test_substitution_single_cidr_matches_default(self, raw_manifest):
        """
        The default fallback in regional_stack.py is ["10.0.0.0/16"]. Verify
        that specific substitution renders exactly one ipBlock.
        """
        docs = _substitute_and_load(raw_manifest, ["10.0.0.0/16"])
        policy = _find_netpol(docs, "allow-vpc-egress", "gco-jobs")
        assert policy is not None
        ip_blocks = []
        for rule in policy["spec"].get("egress", []):
            for peer in rule.get("to", []):
                if "ipBlock" in peer:
                    ip_blocks.append(peer["ipBlock"])
        assert len(ip_blocks) == 1
        assert ip_blocks[0]["cidr"] == "10.0.0.0/16"
