"""The shared per-Region Mooncake master and the network rules it needs.

Store-bearing endpoints, and every endpoint that transfers KV cache over RDMA,
depend on the one ``mooncake-master`` StatefulSet and its headless Service in
the namespace. The monitor creates them when absent and never modifies a
running master, lays down the intra-namespace NetworkPolicies disaggregated
serving needs, and holds back an endpoint's role pods until the master
reports a Ready replica.
"""

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from gco.services.inference_monitor_authority import ResourceAuthorityMixin
from gco.services.inference_monitor_base import logger
from gco.services.inference_monitor_mooncake_config import (
    MAX_BOOTSTRAP_PORT,
    MOONCAKE_BOOTSTRAP_BASE_PORT,
    MOONCAKE_BOOTSTRAP_PORT_SPAN,
    MOONCAKE_MASTER_RPC_PORT,
    MOONCAKE_MASTER_SERVICE,
    MOONCAKE_METADATA_PORT,
)
from gco.services.inference_monitor_services import INFERENCE_POD_SELECTOR


class NetworkPolicyApplyError(Exception):
    """An intra-namespace allow rule could not be applied.

    Raised when materialization-time enforcement fails to create or verify one
    of the allow rules that disaggregated inference depends on. The default-deny
    posture is left intact — only the widening allow rule failed — and ``rule``
    names the offending NetworkPolicy so callers can surface exactly which rule
    could not be applied.
    """

    def __init__(self, rule: str, reason: str):
        self.rule = rule
        self.reason = reason
        super().__init__(f"Network policy {rule!r} could not be applied: {reason}")


# Names of the intra-namespace allow rules the monitor maintains alongside the
# default-deny posture in gco-inference. These mirror the manifest names in
# 03-network-policies.yaml so a failure can point at the same object an operator
# would inspect with kubectl.
NETWORK_POLICY_INFERENCE_INTERNAL = "allow-inference-internal"
NETWORK_POLICY_POD_TO_MASTER = "allow-pod-to-master"
NETWORK_POLICY_POD_TO_METADATA = "allow-pod-to-metadata"
NETWORK_POLICY_RDMA_BOOTSTRAP = "allow-rdma-bootstrap"


# Container image for the shared per-region master. Supplied by the in-region
# deployment so the master tracks the same pinned build the manifests use.
MOONCAKE_MASTER_IMAGE_ENV = "MOONCAKE_MASTER_IMAGE"

# Maximum time a store-bearing endpoint keeps deferring role-pod creation while
# the shared master has not reported a Ready replica. Past this window the
# monitor keeps deferring and stays in the ``creating`` state, but also surfaces
# an error so operators can see the master never came up. The master itself is
# never deleted or modified on account of this timeout.
MOONCAKE_MASTER_READY_TIMEOUT_SECONDS = 600


@dataclass
class MasterReadinessGate:
    """Outcome of gating dependent role-pod creation on the shared master.

    A store-bearing endpoint must not materialize its role pods until the
    single shared ``mooncake-master`` reports a Ready replica. This carries the
    decision a reconcile pass acts on:

    - ``proceed`` is ``True`` only when the master reports at least one Ready
      replica; the caller may then create the dependent role pods and advance
      out of ``creating``. While it is ``False`` the caller materializes no
      dependent pods.
    - ``state`` is the endpoint state to report. It is ``"creating"`` whenever
      creation is deferred (master not ready, still within the wait window,
      timed out, or could not be created) and ``None`` when the gate is open.
    - ``error`` records why creation could not advance: the master did not
      become Ready within the wait window, or the master could not be created.
      It is ``None`` while the master is simply still coming up within the
      window, and ``None`` once the gate is open.
    """

    proceed: bool = False
    state: str | None = None
    error: str | None = None


class MooncakeMasterMixin(ResourceAuthorityMixin):
    """Maintains the shared master and the allow rules, and gates role pods on the master."""

    def _ensure_mooncake_store(self, ns: str, spec: dict[str, Any]) -> None:
        """Maintain the single shared per-region Mooncake master, idempotently.

        The master is region-shared, not per-endpoint: every endpoint that
        needs the store reaches the same ``mooncake-master`` StatefulSet and the
        headless Service that fronts its RPC and metadata ports. This method
        uses create-if-absent semantics, so any number of calls within a region
        converge on exactly one StatefulSet with a single replica and one
        Service. Each object is read first; an existing master is left
        untouched, and a create that loses a race to another writer (409) is
        treated as success, so the running master is never overwritten.

        The StatefulSet runs the master daemon with its built-in HTTP metadata
        server, exposing RPC on :data:`MOONCAKE_MASTER_RPC_PORT` and the
        metadata endpoint on :data:`MOONCAKE_METADATA_PORT`. Both ports are
        published on the headless Service so in-namespace pods can resolve them.

        Args:
            ns: The namespace the master shares with the inference workloads.
            spec: The endpoint spec being reconciled. Its ``mooncake`` block may
                carry a master image override; otherwise the image is taken from
                the in-region deployment's environment.
        """
        mooncake = spec.get("mooncake", {}) or {}
        store = mooncake.get("store", {}) or {}
        image = store.get("master_image") or os.environ.get(MOONCAKE_MASTER_IMAGE_ENV, "").strip()

        labels = {"app": MOONCAKE_MASTER_SERVICE, "project": "gco"}

        # Headless Service exposing both the RPC and metadata ports. A None
        # cluster IP keeps it headless so the StatefulSet's stable network
        # identity resolves directly.
        service = client.V1Service(
            metadata=client.V1ObjectMeta(
                name=MOONCAKE_MASTER_SERVICE,
                namespace=ns,
                labels=labels,
            ),
            spec=client.V1ServiceSpec(
                cluster_ip="None",
                selector={"app": MOONCAKE_MASTER_SERVICE},
                ports=[
                    client.V1ServicePort(
                        name="rpc",
                        port=MOONCAKE_MASTER_RPC_PORT,
                        target_port="rpc",
                        protocol="TCP",
                    ),
                    client.V1ServicePort(
                        name="metadata",
                        port=MOONCAKE_METADATA_PORT,
                        target_port="metadata",
                        protocol="TCP",
                    ),
                ],
            ),
        )

        container = client.V1Container(
            name=MOONCAKE_MASTER_SERVICE,
            image=image,
            command=["mooncake_master"],
            args=[
                f"--port={MOONCAKE_MASTER_RPC_PORT}",
                "--enable_http_metadata_server=true",
                f"--http_metadata_server_port={MOONCAKE_METADATA_PORT}",
            ],
            ports=[
                client.V1ContainerPort(
                    name="rpc",
                    container_port=MOONCAKE_MASTER_RPC_PORT,
                    protocol="TCP",
                ),
                client.V1ContainerPort(
                    name="metadata",
                    container_port=MOONCAKE_METADATA_PORT,
                    protocol="TCP",
                ),
            ],
            security_context=client.V1SecurityContext(
                allow_privilege_escalation=False,
                # The upstream mooncake_master launcher chmods its bundled
                # binary on startup, which needs a writable root filesystem (a
                # read-only root raised OSError: Read-only file system). The pod
                # also runs as root so the chmod of the root-owned binary is
                # permitted. Privilege escalation stays disabled and all
                # capabilities are dropped, so this is constrained root.
                read_only_root_filesystem=False,
                capabilities=client.V1Capabilities(drop=["ALL"]),
            ),
            resources=client.V1ResourceRequirements(
                requests={"cpu": "250m", "memory": "512Mi"},
                limits={"cpu": "1", "memory": "2Gi"},
            ),
            startup_probe=client.V1Probe(
                tcp_socket=client.V1TCPSocketAction(port="rpc"),
                initial_delay_seconds=5,
                period_seconds=5,
                failure_threshold=30,
            ),
            liveness_probe=client.V1Probe(
                tcp_socket=client.V1TCPSocketAction(port="rpc"),
                initial_delay_seconds=15,
                period_seconds=30,
            ),
            readiness_probe=client.V1Probe(
                # The HTTP metadata server returns 400 for a bare GET /metadata
                # (it expects a ?key=), so an HTTP GET readiness probe never
                # passes. Confirm readiness by checking the metadata port is
                # accepting connections instead.
                tcp_socket=client.V1TCPSocketAction(port="metadata"),
                initial_delay_seconds=10,
                period_seconds=15,
            ),
        )

        stateful_set = client.V1StatefulSet(
            metadata=client.V1ObjectMeta(
                name=MOONCAKE_MASTER_SERVICE,
                namespace=ns,
                labels=labels,
            ),
            spec=client.V1StatefulSetSpec(
                service_name=MOONCAKE_MASTER_SERVICE,
                replicas=1,
                selector=client.V1LabelSelector(match_labels={"app": MOONCAKE_MASTER_SERVICE}),
                template=client.V1PodTemplateSpec(
                    metadata=client.V1ObjectMeta(
                        labels=labels,
                        # Keep Karpenter from consolidating the node out from
                        # under the master: it is a single-replica, stateful
                        # control-plane daemon holding KV metadata for every
                        # in-region endpoint, so an eviction drops that state and
                        # disrupts inference. On lightly-loaded clusters
                        # consolidation otherwise evicts it mid-image-pull before
                        # it can even start.
                        annotations={"karpenter.sh/do-not-disrupt": "true"},
                    ),
                    spec=client.V1PodSpec(
                        service_account_name="gco-service-account",
                        automount_service_account_token=False,
                        # The upstream mooncake_master launcher chmods its
                        # bundled binary (root-owned in the image) on startup, so
                        # the master must run as root: a non-root uid cannot
                        # chmod a root-owned file ("Operation not permitted").
                        # gco-inference does not enforce restricted Pod Security
                        # and the no-root rule applies only to user-submitted
                        # jobs, so a root platform daemon is consistent here. The
                        # container still drops all Linux capabilities and
                        # disallows privilege escalation (see its securityContext).
                        security_context=client.V1PodSecurityContext(
                            run_as_user=0,
                            run_as_group=0,
                        ),
                        containers=[container],
                        restart_policy="Always",
                    ),
                ),
            ),
        )

        # Create-if-absent: an existing shared master is the steady state and
        # is left untouched.
        created_service = self._read_or_create(
            partial(
                self.core_v1.read_namespaced_service,
                MOONCAKE_MASTER_SERVICE,
                ns,
                _request_timeout=self._k8s_timeout,
            ),
            partial(
                self.core_v1.create_namespaced_service,
                ns,
                service,
                _request_timeout=self._k8s_timeout,
            ),
        )
        if created_service is None:
            logger.info("Created shared mooncake master service in %s", ns)
        created_stateful_set = self._read_or_create(
            partial(
                self.apps_v1.read_namespaced_stateful_set,
                MOONCAKE_MASTER_SERVICE,
                ns,
                _request_timeout=self._k8s_timeout,
            ),
            partial(
                self.apps_v1.create_namespaced_stateful_set,
                ns,
                stateful_set,
                _request_timeout=self._k8s_timeout,
            ),
        )
        if created_stateful_set is None:
            logger.info("Created shared mooncake master statefulset in %s", ns)

    def _mooncake_master_ready_replicas(self, ns: str) -> int:
        """Return the shared master's Ready replica count, 0 when absent.

        Reads the ``mooncake-master`` StatefulSet status in ``ns``. A missing
        StatefulSet (404) reports zero Ready replicas rather than raising, so a
        caller gating on readiness simply keeps deferring until it appears.

        Args:
            ns: The namespace the shared master lives in.

        Returns:
            The number of Ready replicas the StatefulSet reports, or 0 when it
            does not yet exist or reports no Ready replicas.
        """
        try:
            status = self.apps_v1.read_namespaced_stateful_set_status(
                MOONCAKE_MASTER_SERVICE, ns, _request_timeout=self._k8s_timeout
            )
        except ApiException as e:
            if e.status == 404:
                return 0
            raise

        ready = getattr(getattr(status, "status", None), "ready_replicas", 0)
        return int(ready or 0)

    def _gate_on_mooncake_master(
        self, name: str, ns: str, spec: dict[str, Any]
    ) -> MasterReadinessGate:
        """Gate dependent role-pod creation on the shared master's readiness.

        Maintains the single shared master (create-if-absent) and then decides
        whether the endpoint's dependent role pods may be materialized:

        - If maintaining the master fails, no dependent pods are materialized,
          any existing master is left unmodified, and the endpoint stays in
          ``creating`` carrying a create-failure error.
        - While the master reports fewer than 1 Ready replica, creation is
          deferred and the endpoint stays in ``creating``. The first deferral
          starts a clock; once it exceeds the wait window the endpoint keeps
          deferring and stays in ``creating`` but also surfaces a not-ready
          error. The master is never deleted or modified on account of the
          timeout.
        - Once the master reports at least 1 Ready replica, the gate opens: the
          clock is cleared and the caller may create the role pods and advance
          out of ``creating``.

        Args:
            name: The endpoint name, used to track its first deferral.
            ns: The namespace the master shares with the workloads.
            spec: The endpoint spec being reconciled.

        Returns:
            A :class:`MasterReadinessGate` describing whether to proceed, the
            endpoint state to report, and any error to surface.
        """
        # Maintain the shared master first. A create failure must not produce
        # any dependent pods and must leave an existing master untouched.
        try:
            self._ensure_mooncake_store(ns, spec)
        except ApiException as e:
            logger.error(
                "Could not create shared mooncake master in %s for endpoint %s: %s",
                ns,
                name,
                e,
            )
            return MasterReadinessGate(
                proceed=False,
                state="creating",
                error="shared master could not be created",
            )

        # Apply the intra-namespace allow rules before any role pod is created.
        # A failure here must fail pod materialization while leaving the
        # default-deny posture intact; surface which rule could not be applied.
        try:
            self._ensure_intra_namespace_network_policies(ns, spec)
        except NetworkPolicyApplyError as e:
            logger.error(
                "Could not apply network policy %s in %s for endpoint %s: %s",
                e.rule,
                ns,
                name,
                e.reason,
            )
            return MasterReadinessGate(
                proceed=False,
                state="creating",
                error=f"network policy {e.rule} could not be applied",
            )

        ready_replicas = self._mooncake_master_ready_replicas(ns)
        if ready_replicas >= 1:
            # Master is Ready: open the gate and reset the deferral clock so a
            # later master restart restarts the wait window cleanly.
            if name in self._master_deferral_since:
                logger.info(
                    "Shared master Ready in %s, resuming creation for endpoint %s",
                    ns,
                    name,
                )
                del self._master_deferral_since[name]
            return MasterReadinessGate(proceed=True, state=None, error=None)

        # Master not Ready: defer creation and report creating. Start the clock
        # on the first deferral.
        now = datetime.now(UTC)
        first_deferral = self._master_deferral_since.setdefault(name, now)
        deferred_for = (now - first_deferral).total_seconds()

        if deferred_for >= MOONCAKE_MASTER_READY_TIMEOUT_SECONDS:
            logger.error(
                "Shared master not Ready in %s after %.0fs, still deferring endpoint %s",
                ns,
                deferred_for,
                name,
            )
            return MasterReadinessGate(
                proceed=False,
                state="creating",
                error="shared master did not become Ready",
            )

        logger.info(
            "Deferring creation for endpoint %s in %s until shared master is Ready",
            name,
            ns,
        )
        return MasterReadinessGate(proceed=False, state="creating", error=None)

    def _ensure_intra_namespace_network_policies(self, ns: str, spec: dict[str, Any]) -> None:
        """Apply the intra-namespace allow rules disaggregated inference needs.

        ``03-network-policies.yaml`` isolates ``gco-inference``: every pod's
        egress is limited to DNS, HTTPS and the node's Pod Identity Agent, and
        model pods accept ingress only from the inference proxy and, through
        the rules below, from each other. The manifest ships these four
        widening allow rules too; this re-creates any that are missing
        (create-if-absent) and never touches the namespace's other policies:

        - ``allow-inference-internal`` — managed inference pods exchange TCP
          traffic and may reach the shared master's two fixed ports. This
          permits proxy-to-role serving and bootstrap traffic while excluding
          unselected sources such as the ALB.
        - ``allow-pod-to-master`` — inference pods reach the shared master RPC
          port (:data:`MOONCAKE_MASTER_RPC_PORT`).
        - ``allow-pod-to-metadata`` — inference pods reach the shared metadata
          server (:data:`MOONCAKE_METADATA_PORT`).
        - ``allow-rdma-bootstrap`` — inference pods reach each other on the
          contiguous KV-transfer bootstrap port window starting at the spec's
          ``mooncake.transfer.bootstrap_base_port`` (default
          :data:`MOONCAKE_BOOTSTRAP_BASE_PORT`).

        Each rule is read and, when absent, created independently; a present
        rule (or one another writer creates first, a 409) is the steady state
        and counts as success. No other policy is ever read, modified, or
        deleted, so the namespace's isolation holds regardless of outcome.

        Args:
            ns: The inference namespace the rules apply to.
            spec: The endpoint spec being reconciled; its
                ``mooncake.transfer.bootstrap_base_port`` sizes the bootstrap
                port window.

        Raises:
            NetworkPolicyApplyError: If any single rule cannot be created. The
                error names the failing rule; rules created before the failure
                remain in place and no other policy is touched.
        """
        transfer = (spec.get("mooncake", {}) or {}).get("transfer", {}) or {}
        base_port = transfer.get("bootstrap_base_port", MOONCAKE_BOOTSTRAP_BASE_PORT)
        try:
            base_port = int(base_port)
        except TypeError, ValueError:
            base_port = MOONCAKE_BOOTSTRAP_BASE_PORT
        end_port = min(base_port + MOONCAKE_BOOTSTRAP_PORT_SPAN, MAX_BOOTSTRAP_PORT)

        labels = {"project": "gco"}
        master_selector = client.V1LabelSelector(match_labels={"app": MOONCAKE_MASTER_SERVICE})
        inference_selector = client.V1LabelSelector(match_labels=INFERENCE_POD_SELECTOR)
        inference_peer = [client.V1NetworkPolicyPeer(pod_selector=inference_selector)]
        master_peer = [client.V1NetworkPolicyPeer(pod_selector=master_selector)]
        all_tcp = [client.V1NetworkPolicyPort(protocol="TCP")]

        policies = [
            (
                NETWORK_POLICY_INFERENCE_INTERNAL,
                client.V1NetworkPolicy(
                    metadata=client.V1ObjectMeta(
                        name=NETWORK_POLICY_INFERENCE_INTERNAL, namespace=ns, labels=labels
                    ),
                    spec=client.V1NetworkPolicySpec(
                        pod_selector=inference_selector,
                        policy_types=["Ingress", "Egress"],
                        ingress=[
                            client.V1NetworkPolicyIngressRule(
                                _from=inference_peer,
                                ports=all_tcp,
                            )
                        ],
                        egress=[
                            client.V1NetworkPolicyEgressRule(
                                to=inference_peer,
                                ports=all_tcp,
                            ),
                            client.V1NetworkPolicyEgressRule(
                                to=master_peer,
                                ports=[
                                    client.V1NetworkPolicyPort(
                                        protocol="TCP", port=MOONCAKE_MASTER_RPC_PORT
                                    ),
                                    client.V1NetworkPolicyPort(
                                        protocol="TCP", port=MOONCAKE_METADATA_PORT
                                    ),
                                ],
                            ),
                        ],
                    ),
                ),
            ),
            (
                NETWORK_POLICY_POD_TO_MASTER,
                client.V1NetworkPolicy(
                    metadata=client.V1ObjectMeta(
                        name=NETWORK_POLICY_POD_TO_MASTER, namespace=ns, labels=labels
                    ),
                    spec=client.V1NetworkPolicySpec(
                        pod_selector=master_selector,
                        policy_types=["Ingress"],
                        ingress=[
                            client.V1NetworkPolicyIngressRule(
                                _from=inference_peer,
                                ports=[
                                    client.V1NetworkPolicyPort(
                                        protocol="TCP", port=MOONCAKE_MASTER_RPC_PORT
                                    )
                                ],
                            )
                        ],
                    ),
                ),
            ),
            (
                NETWORK_POLICY_POD_TO_METADATA,
                client.V1NetworkPolicy(
                    metadata=client.V1ObjectMeta(
                        name=NETWORK_POLICY_POD_TO_METADATA, namespace=ns, labels=labels
                    ),
                    spec=client.V1NetworkPolicySpec(
                        pod_selector=master_selector,
                        policy_types=["Ingress"],
                        ingress=[
                            client.V1NetworkPolicyIngressRule(
                                _from=inference_peer,
                                ports=[
                                    client.V1NetworkPolicyPort(
                                        protocol="TCP", port=MOONCAKE_METADATA_PORT
                                    )
                                ],
                            )
                        ],
                    ),
                ),
            ),
            (
                NETWORK_POLICY_RDMA_BOOTSTRAP,
                client.V1NetworkPolicy(
                    metadata=client.V1ObjectMeta(
                        name=NETWORK_POLICY_RDMA_BOOTSTRAP, namespace=ns, labels=labels
                    ),
                    spec=client.V1NetworkPolicySpec(
                        pod_selector=inference_selector,
                        policy_types=["Ingress"],
                        ingress=[
                            client.V1NetworkPolicyIngressRule(
                                _from=inference_peer,
                                ports=[
                                    client.V1NetworkPolicyPort(
                                        protocol="TCP",
                                        port=base_port,
                                        end_port=end_port,
                                    )
                                ],
                            )
                        ],
                    ),
                ),
            ),
        ]

        for rule_name, policy in policies:
            try:
                # An existing policy is the steady state and is left untouched.
                existing = self._read_or_create(
                    partial(
                        self.networking_v1.read_namespaced_network_policy,
                        rule_name,
                        ns,
                        _request_timeout=self._k8s_timeout,
                    ),
                    partial(
                        self.networking_v1.create_namespaced_network_policy,
                        ns,
                        policy,
                        _request_timeout=self._k8s_timeout,
                    ),
                )
            except ApiException as e:
                logger.error(
                    "Could not apply network policy %s in %s: %s",
                    rule_name,
                    ns,
                    e,
                )
                raise NetworkPolicyApplyError(rule_name, e.reason or str(e)) from e
            if existing is None:
                logger.info("Applied network policy %s in %s", rule_name, ns)
