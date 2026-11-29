"""
Inference Monitor — reconciliation controller for inference endpoints.

Runs in each regional EKS cluster and polls the global DynamoDB table
(gco-inference-endpoints) to reconcile desired state with actual
Kubernetes resources. Follows a GitOps-style reconciliation pattern:

    DynamoDB (desired state) → inference_monitor → Kubernetes (actual state)

The monitor:
- Creates and reconciles Deployments, ClusterIP Services, and optional autoscalers
- Terminates in-cluster TLS in an ``endpoint-tls-proxy`` sidecar in every model
  pod; model Services publish only that sidecar's port 8443
- Leaves public routing on the shared ``gco-system/gco-gateway`` HTTPRoute:
  ``/inference`` -> ``gco-system/inference-proxy``
- Deletes the per-endpoint Ingresses releases up to v4.1.0 created
  (``inference-{name}``, ``inference-{name}-proxy``) together with the
  endpoint's other objects, when it is deleted or leaves a Region
- Updates existing deployments when spec changes
- Scales deployments up/down
- Tears down resources when endpoints are deleted
- Reports per-region status back to DynamoDB

Environment Variables:
    CLUSTER_NAME: Name of the EKS cluster
    REGION: AWS region this monitor runs in
    INFERENCE_ENDPOINTS_TABLE_NAME: DynamoDB table name
    RECONCILE_INTERVAL_SECONDS: Seconds between reconciliation loops (default: 15)
    INFERENCE_NAMESPACE: Namespace for inference workloads (default: gco-inference)
    ENDPOINT_TLS_PROXY_IMAGE: Image for the model pods' TLS sidecar (default: the
        pinned multi-arch ``ENDPOINT_TLS_PROXY_IMAGE`` constant)
    METRICS_HOST / METRICS_PORT: Prometheus listener (default: 0.0.0.0:9090)
"""

import asyncio
import contextlib
import logging
import os
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import Any

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from gco.services.inference_monitor_authority import ENDPOINT_NAME_LABEL, _legacy_ingress_names
from gco.services.inference_monitor_base import (
    _LEADER_EPOCH_ANNOTATION,
    _LIFECYCLE_ANNOTATION,
    _REGION_GENERATION_ANNOTATION,
    ForeignEndpointResourceError,
    ReconcileAuthority,
    ReconcileFencedError,
    ResourceCleanupResult,
)
from gco.services.inference_monitor_canary import CanaryMixin
from gco.services.inference_monitor_deployments import (
    AWS_CLI_IMAGE,
    _rolled_out_ready_replicas,
    _vllm_args_name_model,
)
from gco.services.inference_monitor_leadership import (
    LEADER_LEASE_NAME,
    LEASE_DURATION_INTERVALS,
    PASS_STALL_INTERVALS,
)
from gco.services.inference_monitor_mooncake import (
    MooncakeMixin,
    RegionalScopeResolution,
    RegionServicesResolution,
    RoleStatusReport,
    _regional_shared_ssm_parameter_prefix,
)
from gco.services.inference_monitor_mooncake_config import (
    EFA_NODE_SELECTOR_KEY,
    EFA_NODE_SELECTOR_VALUE,
    EFA_RESOURCE_NAME,
    MAX_BOOTSTRAP_PORT,
    MIN_BOOTSTRAP_PORT,
    MOONCAKE_BOOTSTRAP_BASE_PORT,
    MOONCAKE_CONFIG_DIGEST_ANNOTATION,
    MOONCAKE_EFA_NODE_SELECTOR_KEY,
    MOONCAKE_EFA_NODE_SELECTOR_VALUE,
    MOONCAKE_MASTER_SERVICE,
    VLLM_MOONCAKE_BOOTSTRAP_PORT_ENV,
    _resolved_mooncake_transfer,
    apply_efa_scheduling,
    bootstrap_port_for_worker,
    build_kv_transfer_config,
    mooncake_config_digest,
    render_mooncake_config,
)
from gco.services.inference_monitor_mooncake_master import (
    MOONCAKE_MASTER_READY_TIMEOUT_SECONDS,
    NETWORK_POLICY_INFERENCE_INTERNAL,
    NETWORK_POLICY_POD_TO_MASTER,
    NETWORK_POLICY_POD_TO_METADATA,
    NETWORK_POLICY_RDMA_BOOTSTRAP,
    MasterReadinessGate,
    NetworkPolicyApplyError,
)
from gco.services.inference_monitor_pd_proxy import (
    ADMIN_API_KEY_SECRET_DATA_KEY,
    INTERNAL_CA_KEY,
    INTERNAL_CA_VOLUME,
    PD_PROXY_ADMIN_API_KEY_ENV,
    PD_PROXY_CA_FILE,
    PD_PROXY_PORT,
    PD_PROXY_ROLE_LABEL,
    PD_PROXY_SCRIPT_FILENAME,
    PD_PROXY_SCRIPT_PATH,
    AdminApiKeySecretError,
    _pd_proxy_health_probe,
)
from gco.services.inference_monitor_services import (
    INFERENCE_POD_SELECTOR,
    _inference_service_selector,
)
from gco.services.inference_monitor_tls import (
    ENDPOINT_TLS_MOUNT_DIR,
    ENDPOINT_TLS_PORT,
    ENDPOINT_TLS_PORT_NAME,
    ENDPOINT_TLS_PROXY_CONFIG_MOUNT_DIR,
    ENDPOINT_TLS_PROXY_CONTAINER,
    ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION,
    ENDPOINT_TLS_PROXY_IMAGE,
    ENDPOINT_TLS_PROXY_IMAGE_ENV,
    ENDPOINT_TLS_PROXY_SCRIPT_FILENAME,
    ENDPOINT_TLS_PROXY_SCRIPT_PATH,
    ENDPOINT_TLS_PROXY_SCRIPT_VOLUME,
    ENDPOINT_TLS_SECRET,
    ENDPOINT_TLS_VOLUME,
    MODEL_POD_TERMINATION_GRACE_SECONDS,
    SKIP_CONTAINERS_ANNOTATION,
    EndpointTLSProxy,
    _merge_skip_containers,
    _model_server_port,
    _released_tls_proxy_digests,
    _service_publishes_only_tls,
    _tls_proxy_config_map_name,
    build_endpoint_tls_proxy,
)
from gco.services.inference_store import InferenceEndpointStore
from gco.services.k8s_client import BoundedApiClient, k8s_api_timeout_from_env
from gco.services.leader_lease import LeaseObserver
from gco.services.structured_logging import configure_structured_logging

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``InferenceMonitor._reconcile_endpoint_authorized`` -> ``diagrams/code_diagrams/gco/services/inference_monitor.InferenceMonitor__reconcile_endpoint_authorized.html``
#     (PNG: ``diagrams/code_diagrams/gco/services/inference_monitor.InferenceMonitor__reconcile_endpoint_authorized.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END

# The names tests and the CI workflows import from this module, the service's
# entry point. The ones the ``inference_monitor_*`` modules define are imported
# above so they stay importable from here.
__all__ = [
    "ADMIN_API_KEY_SECRET_DATA_KEY",
    "AWS_CLI_IMAGE",
    "EFA_NODE_SELECTOR_KEY",
    "EFA_NODE_SELECTOR_VALUE",
    "EFA_RESOURCE_NAME",
    "ENDPOINT_NAME_LABEL",
    "ENDPOINT_TLS_MOUNT_DIR",
    "ENDPOINT_TLS_PORT",
    "ENDPOINT_TLS_PORT_NAME",
    "ENDPOINT_TLS_PROXY_CONFIG_MOUNT_DIR",
    "ENDPOINT_TLS_PROXY_CONTAINER",
    "ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION",
    "ENDPOINT_TLS_PROXY_IMAGE",
    "ENDPOINT_TLS_PROXY_IMAGE_ENV",
    "ENDPOINT_TLS_PROXY_SCRIPT_FILENAME",
    "ENDPOINT_TLS_PROXY_SCRIPT_PATH",
    "ENDPOINT_TLS_PROXY_SCRIPT_VOLUME",
    "ENDPOINT_TLS_SECRET",
    "ENDPOINT_TLS_VOLUME",
    "INFERENCE_POD_SELECTOR",
    "INTERNAL_CA_KEY",
    "INTERNAL_CA_VOLUME",
    "LEADER_LEASE_NAME",
    "LEASE_DURATION_INTERVALS",
    "MAX_BOOTSTRAP_PORT",
    "MIN_BOOTSTRAP_PORT",
    "MODEL_POD_TERMINATION_GRACE_SECONDS",
    "MOONCAKE_BOOTSTRAP_BASE_PORT",
    "MOONCAKE_CONFIG_DIGEST_ANNOTATION",
    "MOONCAKE_EFA_NODE_SELECTOR_KEY",
    "MOONCAKE_EFA_NODE_SELECTOR_VALUE",
    "MOONCAKE_MASTER_READY_TIMEOUT_SECONDS",
    "MOONCAKE_MASTER_SERVICE",
    "NETWORK_POLICY_INFERENCE_INTERNAL",
    "NETWORK_POLICY_POD_TO_MASTER",
    "NETWORK_POLICY_POD_TO_METADATA",
    "NETWORK_POLICY_RDMA_BOOTSTRAP",
    "PASS_STALL_INTERVALS",
    "PD_PROXY_ADMIN_API_KEY_ENV",
    "PD_PROXY_CA_FILE",
    "PD_PROXY_PORT",
    "PD_PROXY_ROLE_LABEL",
    "PD_PROXY_SCRIPT_FILENAME",
    "PD_PROXY_SCRIPT_PATH",
    "SKIP_CONTAINERS_ANNOTATION",
    "VLLM_MOONCAKE_BOOTSTRAP_PORT_ENV",
    "_LEADER_EPOCH_ANNOTATION",
    "_LIFECYCLE_ANNOTATION",
    "_REGION_GENERATION_ANNOTATION",
    "AdminApiKeySecretError",
    "EndpointTLSProxy",
    "ForeignEndpointResourceError",
    "InferenceMonitor",
    "MasterReadinessGate",
    "NetworkPolicyApplyError",
    "ReconcileAuthority",
    "ReconcileFencedError",
    "RegionServicesResolution",
    "RegionalScopeResolution",
    "ResourceCleanupResult",
    "RoleStatusReport",
    "_inference_service_selector",
    "_legacy_ingress_names",
    "_merge_skip_containers",
    "_model_server_port",
    "_pd_proxy_health_probe",
    "_regional_shared_ssm_parameter_prefix",
    "_released_tls_proxy_digests",
    "_resolved_mooncake_transfer",
    "_service_publishes_only_tls",
    "_vllm_args_name_model",
    "apply_efa_scheduling",
    "bootstrap_port_for_worker",
    "build_endpoint_tls_proxy",
    "build_kv_transfer_config",
    "create_inference_monitor_from_env",
    "main",
    "mooncake_config_digest",
    "render_mooncake_config",
]


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


# How long a leader pass pauses between two endpoints so the event loop can run
# the SIGTERM handler (see InferenceMonitor._stop_requested_at_safe_point).
_SAFE_POINT_PAUSE_SECONDS = 0.001


@dataclass(frozen=True)
class EndpointResourceInventory:
    """Deterministic names of every top-level Kubernetes object owned by an endpoint."""

    deployments: tuple[str, ...]
    services: tuple[str, ...]
    horizontal_pod_autoscalers: tuple[str, ...]
    scaled_objects: tuple[str, ...]
    config_maps: tuple[str, ...]
    legacy_ingresses: tuple[str, ...]
    generated_admin_secret: str


class InferenceMonitor(CanaryMixin, MooncakeMixin):
    """
    Reconciliation controller for inference endpoints.

    Polls DynamoDB for desired endpoint state and reconciles with
    the actual Kubernetes resources in the local cluster.

    ``lease_clock`` is the monotonic clock that times leader Lease holds.
    """

    def __init__(
        self,
        cluster_id: str,
        region: str,
        store: InferenceEndpointStore,
        namespace: str = "gco-inference",
        reconcile_interval: int = 15,
        *,
        lease_clock: Callable[[], float] = time.monotonic,
    ):
        self.cluster_id = cluster_id
        self.region = region
        self.store = store
        self.namespace = namespace
        self.reconcile_interval = reconcile_interval
        self._running = False

        # Initialize Kubernetes clients
        try:
            config.load_incluster_config()
            logger.info("Loaded in-cluster Kubernetes configuration")
        except config.ConfigException:
            try:
                config.load_kube_config()
                logger.info("Loaded local Kubernetes configuration")
            except config.ConfigException as e:
                logger.error("Failed to load Kubernetes configuration: %s", e)
                raise

        # Every typed API shares this process's one bounded client. A typed
        # API class built without one creates its own ApiClient, a new
        # connection pool and so a new TLS handshake with the API server, on
        # every call. The typed classes themselves are thin wrappers, built
        # where they are used.
        self._k8s_timeout = k8s_api_timeout_from_env()
        self.api_client = BoundedApiClient(default_request_timeout=self._k8s_timeout)
        self.apps_v1 = client.AppsV1Api(self.api_client)
        self.core_v1 = client.CoreV1Api(self.api_client)
        self.networking_v1 = client.NetworkingV1Api(self.api_client)
        self.discovery_v1 = client.DiscoveryV1Api(self.api_client)

        # Health watchdog: tracks when each endpoint first became unready.
        # Inference traffic enters through the shared ``gco-system/gco-gateway``
        # HTTPRoute at ``/inference`` and then ``gco-system/inference-proxy``, so
        # model readiness never mutates shared Gateway API resources. Once this
        # threshold is exceeded, reconciliation emits an explicit degraded-state
        # warning while the proxy continues returning 503 until a replica is ready.
        self._unready_since: dict[str, datetime] = {}
        self._unhealthy_threshold_seconds = int(
            os.environ.get("INFERENCE_UNHEALTHY_THRESHOLD_SECONDS", "300")
        )  # 5 minutes default

        # Master-readiness gate: tracks when each store-bearing endpoint first
        # deferred its role-pod creation because the shared master was not yet
        # Ready. The entry is cleared once the master reports a Ready replica so
        # a later restart of the master restarts the clock cleanly.
        self._master_deferral_since: dict[str, datetime] = {}

        # Leader authority is renewed from a dedicated thread while reconcile
        # performs synchronous Kubernetes calls. The per-acquisition epoch is
        # also stamped on endpoint-owned objects; object UID/resourceVersion
        # preconditions remain the hard fence if a process resumes after losing
        # the Lease.
        self._lease_name: str | None = None
        self._lease_holder: str | None = None
        self._leader_epoch: str | None = None
        self._leadership_lost = threading.Event()
        # Holds are timed on ``lease_clock``; a holder's renewTime is never
        # compared with this process's wall clock. This process's own hold
        # lapses one Lease duration after its last acquire or renew write that
        # succeeded, stamped when the write was sent (so never later than
        # another replica can first see the record); None while it holds
        # nothing. Any other record lapses once the observer has seen it
        # unchanged for the duration the record declares.
        self._lease_clock = lease_clock
        self._lease_written_at: float | None = None
        self._lease_observer = LeaseObserver(lease_clock)
        self._active_authority: ReconcileAuthority | None = None
        # Every endpoint record's name in the current pass's snapshot, used to
        # tell whether an unlabelled object's name is another endpoint's too.
        self._endpoint_names: frozenset[str] = frozenset()

        # A leader pass that finishes no endpoint for this long is wedged (a
        # call that never returns, say). The renewal thread then stops renewing
        # the Lease, so it expires and a standby takes over instead of this
        # process holding leadership for as long as the pass hangs.
        self._pass_stall_seconds = PASS_STALL_INTERVALS * max(1.0, float(reconcile_interval))
        # A process whose loop has shown no progress (a finished iteration,
        # leader or standby, or a step of a running pass) for longer than this
        # is wedged, and its liveness probe fails. It is the stall deadline
        # plus one Lease duration, so a wedged leader's standby has taken over
        # before the kubelet restarts it (195 s at the default 15 s interval).
        self._liveness_window_seconds = self._pass_stall_seconds + (
            LEASE_DURATION_INTERVALS * max(1.0, float(reconcile_interval))
        )

        # Metrics
        self._reconcile_count = 0
        self._errors_count = 0
        # Monotonic stamp of the last completed loop iteration (leader pass or
        # standby lease check). Exported as seconds_since_last_pass, and with
        # the last pass step as seconds_since_last_progress, which the liveness
        # probe reads, so a loop that is wedged rather than crashed restarts;
        # initialised at construction so the gauges exist before the first
        # iteration and grow if the loop never starts.
        self._last_loop_completed_at = time.monotonic()
        # Last progress of the running leader pass (see _pass_stall_seconds).
        self._pass_progress_at = self._last_loop_completed_at

        # Set by stop(): the running pass starts no further endpoint and the
        # pause between passes ends at once. start() makes a fresh one.
        self._stopping = asyncio.Event()

    # ------------------------------------------------------------------
    # Reconciliation loop
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start reconciliation under an independently renewed leader Lease."""
        if self._running:
            logger.warning("Inference monitor already running")
            return
        self._running = True
        self._stopping = asyncio.Event()
        logger.info(
            "Starting inference monitor for %s in %s (interval=%ds)",
            self.cluster_id,
            self.region,
            self.reconcile_interval,
        )

        pod_name = os.environ.get("HOSTNAME", f"monitor-{id(self)}")
        lease_name = LEADER_LEASE_NAME
        self._lease_name = lease_name
        self._lease_holder = pod_name

        try:
            while self._running:
                try:
                    if self._try_acquire_lease(lease_name, pod_name):
                        with self._renewing_leadership():
                            await self.reconcile()
                    else:
                        logger.debug("Not the leader, waiting...")
                except ReconcileFencedError as error:
                    logger.warning("Reconciliation stopped after authority loss: %s", error)
                except Exception as error:
                    logger.error("Reconciliation error: %s", error, exc_info=True)
                    self._errors_count += 1
                self._last_loop_completed_at = time.monotonic()
                try:
                    await self._pause_between_passes()
                except Exception as error:
                    logger.error("Sleep interrupted: %s", error)
                    break
        finally:
            # No pass is running any more: hand the Lease over now instead of
            # leaving the standby to wait for it to expire.
            self._release_lease()

    async def _pause_between_passes(self) -> None:
        """Wait one reconcile interval, or only until stop() is called."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), timeout=self.reconcile_interval)

    async def _stop_requested_at_safe_point(self) -> bool:
        """Let the event loop run, then report whether stop() has been called.

        A pass makes its Kubernetes and DynamoDB calls synchronously, so the
        SIGTERM handler, which the event loop runs as a callback, can run only
        where the pass yields: here, between two endpoints. The pause is above
        zero so the loop handles a signal that arrived during the previous
        endpoint before the pass resumes; once it has, the pass starts no
        further endpoint.
        """
        await asyncio.sleep(_SAFE_POINT_PAUSE_SECONDS)
        return self._stopping.is_set()

    def stop(self) -> None:
        """Stop the reconciliation loop and prevent additional mutations.

        A running pass starts no further endpoint, the pause between passes
        ends, and start() then releases the leader Lease and returns.
        """
        self._running = False
        self._leadership_lost.set()
        self._stopping.set()
        logger.info("Inference monitor stopped")

    async def reconcile(self) -> list[dict[str, Any]]:
        """Run one reconciliation cycle with generation-fenced deletion."""
        self._reconcile_count += 1
        actions: list[dict[str, Any]] = []
        try:
            endpoints = self.store.list_endpoints()
        except Exception as e:
            logger.error("Failed to list endpoints from DynamoDB: %s", e)
            return actions
        self._endpoint_names = frozenset(
            name for endpoint in endpoints if isinstance(name := endpoint.get("endpoint_name"), str)
        )

        # Records written before lifecycle fencing are upgraded from their
        # DynamoDB snapshot before any Kubernetes mutation. The update is
        # conditional on ``updated_at``; a concurrent writer wins and this pass
        # simply retries from the next scan. Direct method-level test fixtures
        # without a persistence timestamp remain outside this production path.
        normalized_endpoints: list[dict[str, Any]] = []
        for stored in endpoints:
            endpoint = stored
            if not self._lifecycle_metadata_complete(stored) and isinstance(
                stored.get("updated_at"), str
            ):
                upgraded = self.store.ensure_lifecycle_metadata(stored)
                if not isinstance(upgraded, dict):
                    continue
                endpoint = upgraded
                actions.append(
                    {
                        "action": "initialize_lifecycle",
                        "endpoint": endpoint.get("endpoint_name", "unknown"),
                    }
                )
            normalized_endpoints.append(endpoint)
        endpoints = normalized_endpoints

        for endpoint in endpoints:
            name = endpoint.get("endpoint_name", "unknown")
            if await self._stop_requested_at_safe_point():
                logger.info("Shutting down: pass ends before endpoint %s", name)
                return actions
            self._mark_pass_progress()
            try:
                action = await self._reconcile_endpoint(endpoint)
                if action:
                    actions.append(action)
            except ReconcileFencedError as error:
                # Authority loss is not endpoint health. Another leader may
                # already have written the terminal acknowledgement; a stale
                # error write must never regress that quorum to ``error``.
                logger.warning("Stopped stale reconciliation for %s: %s", name, error)
                continue
            except Exception as e:
                logger.error("Failed to reconcile endpoint %s: %s", name, e)
                self._errors_count += 1
                status_conditions = self._status_write_conditions(
                    endpoint,
                    deleting=endpoint.get("desired_state") == "deleted",
                )
                self.store.update_region_status(
                    name,
                    self.region,
                    "error",
                    error=str(e),
                    **status_conditions,
                )

        # Any monitor may purge, but only from a strong snapshot containing a
        # fresh terminal acknowledgement for every immutable deletion member.
        # Each acknowledgement itself represents two child-complete inventory
        # sweeps, and the delete is conditioned on the same lifecycle,
        # generation, and updated_at snapshot.
        for endpoint in endpoints:
            if endpoint.get("desired_state") != "deleted":
                continue
            if await self._stop_requested_at_safe_point():
                logger.info("Shutting down: pass ends before the remaining purges")
                return actions
            self._mark_pass_progress()
            ep_name = endpoint.get("endpoint_name")
            if not isinstance(ep_name, str):
                continue
            try:
                latest = self.store.get_endpoint(ep_name, consistent_read=True)
            except Exception as e:
                logger.warning("Failed to refresh deleted endpoint %s: %s", ep_name, e)
                continue
            if not isinstance(latest, dict) or latest.get("desired_state") != "deleted":
                continue
            lifecycle_id = latest.get("lifecycle_id")
            generation = latest.get("deletion_generation")
            deletion_regions = latest.get("deletion_regions")
            updated_at = latest.get("updated_at")
            if not all(
                isinstance(value, str) and value for value in (lifecycle_id, generation, updated_at)
            ):
                continue
            if not isinstance(deletion_regions, list) or not deletion_regions:
                continue
            cleanup_regions = {
                region for region in deletion_regions if isinstance(region, str) and region
            }
            if len(cleanup_regions) != len(deletion_regions):
                continue
            raw_status = latest.get("region_status")
            region_status = raw_status if isinstance(raw_status, dict) else {}
            if not all(
                isinstance(region_status.get(region), dict)
                and region_status[region].get("state") == "deleted"
                and region_status[region].get("lifecycle_id") == lifecycle_id
                and region_status[region].get("deletion_generation") == generation
                and region_status[region].get("absence_observations", 0) >= 2
                for region in cleanup_regions
            ):
                continue
            try:
                deleted = self.store.delete_endpoint(
                    ep_name,
                    expected_updated_at=updated_at,
                    expected_lifecycle_id=lifecycle_id,
                    expected_deletion_generation=generation,
                )
                if not deleted:
                    continue
                logger.info(
                    "Purged endpoint %s lifecycle %s generation %s",
                    ep_name,
                    lifecycle_id,
                    generation,
                )
                actions.append({"action": "purge", "endpoint": ep_name})
            except Exception as e:
                logger.warning("Failed to purge endpoint %s: %s", ep_name, e)
        return actions

    async def _reconcile_endpoint(self, endpoint: dict[str, Any]) -> dict[str, Any] | None:
        """Reconcile one endpoint under immutable Kubernetes provenance."""
        authority = self._authority_from_endpoint(endpoint)
        previous = self._active_authority
        self._active_authority = authority
        try:
            return await self._reconcile_endpoint_authorized(endpoint)
        finally:
            self._active_authority = previous

    async def _reconcile_endpoint_authorized(
        self, endpoint: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Implementation for one endpoint after authority has been installed."""
        name = endpoint["endpoint_name"]
        desired_state = endpoint.get("desired_state", "deploying")
        target_regions = endpoint.get("target_regions", [])
        spec = endpoint.get("spec", {})
        ns = endpoint.get("namespace", self.namespace)

        lifecycle_value = endpoint.get("lifecycle_id")
        lifecycle_id = (
            lifecycle_value if isinstance(lifecycle_value, str) and lifecycle_value else None
        )

        if desired_state == "deleted":
            generation = endpoint.get("deletion_generation")
            deletion_regions = endpoint.get("deletion_regions")
            if not isinstance(generation, str) or not isinstance(deletion_regions, list):
                # Upgrade a legacy or interrupted delete transition atomically;
                # the next pass sees the persisted immutable snapshot.
                self.store.update_desired_state(
                    name,
                    "deleted",
                    expected_lifecycle_id=lifecycle_id,
                )
                return {"action": "initialize_deletion", "endpoint": name}
            if self.region not in deletion_regions:
                return None
            if self._cleanup_ack_is_terminal(endpoint, self.region):
                # Durable current-generation acknowledgement makes completed
                # non-target work quiescent: no Kubernetes reads and no DDB write.
                return None
            return self._reconcile_deleted(endpoint, ns, spec if isinstance(spec, dict) else None)

        if self.region not in target_regions:
            cleanup_regions = endpoint.get("cleanup_regions")
            if not isinstance(cleanup_regions, list) or self.region not in cleanup_regions:
                return None
            if self._cleanup_ack_is_terminal(endpoint, self.region):
                return None
            cleanup = self._delete_resources(
                name,
                ns,
                spec if isinstance(spec, dict) else None,
                expected_lifecycle_id=lifecycle_id,
            )
            state, written = self._record_cleanup_observation(endpoint, cleanup)
            return {
                "action": "cleanup",
                "endpoint": name,
                "reason": "region_removed",
                "cleanup_complete": state == "deleted" and written,
            }

        if desired_state in ("deploying", "running"):
            if not isinstance(spec, dict):
                error = "endpoint spec must be a mapping"
            elif "mooncake" in spec and "canary" in spec:
                error = "endpoint spec cannot combine 'mooncake' and 'canary' blocks"
            else:
                return await self._reconcile_running(name, ns, spec, endpoint)
            logger.error("Rejecting invalid endpoint %s: %s", name, error)
            self.store.update_region_status(
                name,
                self.region,
                "failed",
                error=error,
                **self._status_write_conditions(endpoint),
            )
            return {"action": "reject", "endpoint": name, "reason": "invalid_spec"}
        if desired_state == "stopped":
            return self._reconcile_stopped(
                name,
                ns,
                spec if isinstance(spec, dict) else None,
                endpoint,
            )
        return None

    async def _reconcile_running(
        self,
        name: str,
        namespace: str,
        spec: dict[str, Any],
        endpoint: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Ensure the endpoint is running with the correct spec."""
        status_conditions = self._status_write_conditions(endpoint)
        # Specs carrying a ``mooncake`` block take the disaggregated path. The
        # branch returns ``None`` when no such block is present, so a plain
        # endpoint falls through to the single-Deployment path below unchanged.
        mooncake_action = await self._reconcile_mooncake(name, namespace, spec, endpoint)
        if mooncake_action is not None:
            return mooncake_action

        deployment = self._get_deployment(name, namespace)
        configured_replicas = spec.get("replicas", 1)
        raw_autoscaling = spec.get("autoscaling", {})
        autoscaling = raw_autoscaling if isinstance(raw_autoscaling, dict) else {}
        autoscaling_enabled = bool(autoscaling.get("enabled"))

        if deployment is None:
            # A missing Deployment is still an ownership handoff boundary. Do
            # not recreate it until every obsolete HPA/KEDA owner is absent.
            if autoscaling_enabled:
                ownership = self._reconcile_classic_autoscaler(
                    name,
                    namespace,
                    spec,
                    apply_desired=False,
                )
            else:
                ownership = self._delete_autoscalers(
                    (name,),
                    (name, f"keda-hpa-{name}"),
                    namespace,
                )
            if not ownership.complete:
                ownership_status_kwargs: dict[str, Any] = {}
                if ownership.error_message:
                    ownership_status_kwargs["error"] = ownership.error_message
                self.store.update_region_status(
                    name,
                    self.region,
                    "updating",
                    replicas_ready=0,
                    replicas_desired=0,
                    **status_conditions,
                    **ownership_status_kwargs,
                )
                return {
                    "action": "reconcile_autoscaler",
                    "endpoint": name,
                    "cleanup_complete": False,
                }

            logger.info("Creating endpoint %s in %s", name, self.region)
            self._ensure_tls_proxy_configmap(name, namespace)
            self._create_deployment(name, namespace, spec)
            self._create_service(name, namespace, spec)
            if autoscaling_enabled:
                self._create_or_update_hpa(name, namespace, spec)
            self.store.update_region_status(
                name,
                self.region,
                "creating",
                replicas_desired=(
                    int(autoscaling.get("min_replicas", 1))
                    if autoscaling_enabled
                    else configured_replicas
                ),
                **status_conditions,
            )
            return {"action": "create", "endpoint": name}

        # Deployment exists — ensure its Service exists. Public traffic follows
        # ``gco-system/gco-gateway``'s shared ``/inference`` HTTPRoute to
        # ``gco-system/inference-proxy``, which then reaches this endpoint's
        # ClusterIP Service on its TLS sidecar port.
        self._ensure_service(name, namespace, spec)

        # Endpoints created before the TLS sidecar existed gain it here, in
        # place; the resulting rollout is observed through ready replicas like
        # any other template change, so the pass carries on.
        self._ensure_tls_proxy_configmap(name, namespace)
        self._converge_endpoint_tls_proxy(
            name,
            namespace,
            deployment,
            config_map_name=_tls_proxy_config_map_name(name),
            fallback_port=spec.get("port", 8000),
        )

        # Once enabled, HPA/KEDA is the sole owner of Deployment
        # ``spec.replicas``; the static endpoint count must never fight it.
        # Controller creation/handoff runs after capturing live replica status
        # below so a pending ownership transition can report useful progress.

        observed_desired = getattr(deployment.spec, "replicas", None)
        live_desired_replicas = (
            int(observed_desired) if observed_desired is not None else configured_replicas
        )
        current_replicas = live_desired_replicas
        ready_replicas = int(getattr(deployment.status, "ready_replicas", 0) or 0)
        # During enabled -> disabled handoff the old owner still controls this
        # observed value. Report it until static reconciliation actually takes
        # ownership, rather than publishing an aspirational configured count.
        status_desired_replicas = live_desired_replicas
        readiness_floor = (
            int(autoscaling.get("min_replicas", 1)) if autoscaling_enabled else configured_replicas
        )

        self._check_health_watchdog(
            name,
            namespace,
            ready_replicas,
            status_desired_replicas,
            spec,
            endpoint,
        )

        autoscaler_cleanup: ResourceCleanupResult
        if autoscaling_enabled:
            # Reconcile on every existing-Deployment pass to repair partial
            # creation and configuration drift. Ownership handoffs remain
            # updating until the obsolete controller is actually absent.
            autoscaler_cleanup = self._reconcile_classic_autoscaler(name, namespace, spec)
        else:
            # Static ownership is explicit even when the autoscaling block was
            # removed entirely: stale HPA/KEDA objects must never regain count.
            autoscaler_cleanup = self._delete_autoscalers(
                (name,),
                (name, f"keda-hpa-{name}"),
                namespace,
            )

        if not autoscaler_cleanup.complete:
            status_kwargs: dict[str, Any] = {}
            if autoscaler_cleanup.error_message:
                status_kwargs["error"] = autoscaler_cleanup.error_message
            self.store.update_region_status(
                name,
                self.region,
                "updating",
                replicas_ready=ready_replicas,
                replicas_desired=status_desired_replicas,
                **status_conditions,
                **status_kwargs,
            )
            return {
                "action": "reconcile_autoscaler",
                "endpoint": name,
                "cleanup_complete": False,
            }

        if not autoscaling_enabled and current_replicas != configured_replicas:
            logger.info(
                "Scaling endpoint %s: %d → %d replicas",
                name,
                current_replicas,
                configured_replicas,
            )
            self._scale_deployment(name, namespace, configured_replicas)
            self.store.update_region_status(
                name,
                self.region,
                "updating",
                replicas_ready=ready_replicas,
                replicas_desired=configured_replicas,
                **status_conditions,
            )
            return {"action": "scale", "endpoint": name, "replicas": configured_replicas}

        # Check if image changed
        current_image = self._get_deployment_image(deployment)
        desired_image = self._resolve_image_for_region(spec) if spec.get("image") else ""
        if current_image and desired_image and current_image != desired_image:
            logger.info("Updating endpoint %s image: %s → %s", name, current_image, desired_image)
            self._update_deployment_image(name, namespace, desired_image)
            self.store.update_region_status(
                name,
                self.region,
                "updating",
                replicas_ready=ready_replicas,
                replicas_desired=status_desired_replicas,
                **status_conditions,
            )
            return {"action": "update_image", "endpoint": name, "image": desired_image}

        # Reconcile canary first and publish only observed readiness. The
        # authenticated proxy will not sample canary traffic until this exact
        # region reports the matching image fully Ready.
        canary = spec.get("canary")
        canary_status = None
        if isinstance(canary, dict):
            canary_status = self._reconcile_canary(name, namespace, spec, canary, endpoint)
        else:
            self._cleanup_canary(name, namespace)

        # For an autoscaled endpoint, readiness means the configured minimum
        # serving capacity is available. During ordinary scale-out the live HPA
        # target can temporarily exceed Ready pods without making a healthy
        # endpoint flap back to "creating". Keep reporting that live target so
        # status and watchdog diagnostics remain truthful.
        state = "running" if ready_replicas >= readiness_floor else "creating"
        # Pods of the previous template keep the region serving through a
        # rolling update, but the update is done only once pods of the current
        # template meet the floor; until then the endpoint is not promoted.
        rollout_complete = _rolled_out_ready_replicas(deployment) >= readiness_floor
        extra: dict[str, Any] = {}
        if canary_status is not None:
            extra["canary"] = canary_status
        if state == "running" and not rollout_complete:
            extra["rollout_complete"] = False
        self.store.update_region_status(
            name,
            self.region,
            state,
            replicas_ready=ready_replicas,
            replicas_desired=status_desired_replicas,
            extra=extra or None,
            **status_conditions,
        )

        self._promote_deploying_endpoint(name, endpoint, state, rollout_complete=rollout_complete)

        return None

    def _reconcile_stopped(
        self,
        name: str,
        namespace: str,
        spec: dict[str, Any] | None = None,
        endpoint: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Remove every possible autoscaler owner before scaling all roles to zero.

        The roles are the Mooncake role Deployments and PD proxy, or a classic
        endpoint's Deployment and its ``{name}-canary``; another endpoint's
        Deployment at one of those names is left alone.
        """
        mooncake_endpoint = isinstance(spec, dict) and isinstance(spec.get("mooncake"), dict)
        self._unready_since.pop(name, None)
        self._master_deferral_since.pop(name, None)
        status_conditions = self._status_write_conditions(endpoint or {})
        role_names = (name, f"{name}-prefill", f"{name}-decode")
        cleanup = self._delete_autoscalers(
            role_names,
            (
                name,
                f"{name}-prefill",
                f"{name}-decode",
                f"keda-hpa-{name}",
                f"keda-hpa-{name}-prefill",
                f"keda-hpa-{name}-decode",
            ),
            namespace,
        )
        # A classic endpoint's canary serves the same model on its own GPU
        # replicas, so a stop scales it too and counts it in the totals.
        deployment_names = (
            (*role_names, f"{name}-proxy") if mooncake_endpoint else (name, f"{name}-canary")
        )
        deployments = {
            deployment_name: self._get_owned_deployment(deployment_name, namespace)
            for deployment_name in deployment_names
        }
        ready_replicas = sum(
            int(getattr(getattr(deployment, "status", None), "ready_replicas", 0) or 0)
            for deployment in deployments.values()
            if deployment is not None
        )
        desired_replicas = sum(
            int(getattr(getattr(deployment, "spec", None), "replicas", 0) or 0)
            for deployment in deployments.values()
            if deployment is not None
        )
        if not cleanup.complete:
            status_kwargs: dict[str, Any] = {}
            if cleanup.error_message:
                status_kwargs["error"] = cleanup.error_message
            self.store.update_region_status(
                name,
                self.region,
                "stopping",
                replicas_ready=ready_replicas,
                replicas_desired=desired_replicas,
                **status_conditions,
                **status_kwargs,
            )
            return {"action": "stop", "endpoint": name, "cleanup_complete": False}

        scaled = False
        for deployment_name, deployment in deployments.items():
            if deployment is None:
                continue
            current_replicas = int(getattr(getattr(deployment, "spec", None), "replicas", 0) or 0)
            if current_replicas <= 0:
                continue
            logger.info("Stopping endpoint role %s (scaling to 0)", deployment_name)
            self._scale_deployment(deployment_name, namespace, 0)
            scaled = True

        self.store.update_region_status(
            name,
            self.region,
            "stopped",
            replicas_ready=0,
            replicas_desired=0,
            **status_conditions,
        )
        if scaled:
            return {"action": "stop", "endpoint": name, "cleanup_complete": True}
        return None

    def _reconcile_deleted(
        self,
        endpoint: dict[str, Any],
        namespace: str,
        spec: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Converge all parents and generated children to stable absence."""
        name = endpoint["endpoint_name"]
        lifecycle_id = endpoint.get("lifecycle_id")
        if not isinstance(lifecycle_id, str) or not lifecycle_id:
            raise RuntimeError("Endpoint deletion requires an immutable lifecycle id")
        self._unready_since.pop(name, None)
        self._master_deferral_since.pop(name, None)
        logger.info("Reconciling deletion of endpoint %s from %s", name, self.region)
        cleanup = self._delete_resources(
            name,
            namespace,
            spec,
            expected_lifecycle_id=lifecycle_id,
        )
        state, written = self._record_cleanup_observation(endpoint, cleanup)
        return {
            "action": "delete",
            "endpoint": name,
            "cleanup_complete": state == "deleted" and written,
        }

    @staticmethod
    def _endpoint_resource_inventory(name: str) -> EndpointResourceInventory:
        """Return every deterministic endpoint-owned resource name.

        The shared ``mooncake-master`` Service/StatefulSet and any Secret named
        by the user are deliberately excluded.
        """
        return EndpointResourceInventory(
            deployments=(
                name,
                f"{name}-canary",
                f"{name}-prefill",
                f"{name}-decode",
                f"{name}-proxy",
            ),
            services=(
                name,
                f"{name}-canary",
                f"{name}-prefill",
                f"{name}-decode",
                f"{name}-proxy",
            ),
            horizontal_pod_autoscalers=(
                name,
                f"{name}-prefill",
                f"{name}-decode",
                f"keda-hpa-{name}",
                f"keda-hpa-{name}-prefill",
                f"keda-hpa-{name}-decode",
            ),
            scaled_objects=(
                name,
                f"{name}-prefill",
                f"{name}-decode",
            ),
            config_maps=(
                f"{name}-mooncake",
                f"{name}-pd-proxy",
                _tls_proxy_config_map_name(name),
            ),
            legacy_ingresses=_legacy_ingress_names(name),
            generated_admin_secret=f"{name}-admin",
        )

    @staticmethod
    def _generated_child_matches(
        item: Any,
        kind: str,
        deployment_names: tuple[str, ...],
        service_names: tuple[str, ...],
        replica_set_names: tuple[str, ...] = (),
    ) -> bool:
        """Match generated children only through exact parent identity."""
        metadata = getattr(item, "metadata", None)
        child_name = getattr(metadata, "name", None)
        labels = getattr(metadata, "labels", None)
        labels = labels if isinstance(labels, dict) else {}
        owner_references = getattr(metadata, "owner_references", None)
        owners = owner_references if isinstance(owner_references, (list, tuple)) else ()

        if kind in {"replicaset", "pod"}:
            app_name = labels.get("app")
            if app_name not in deployment_names:
                return False
            if labels.get("project") != "gco" or labels.get("gco.io/type") != "inference":
                return False
            if not owners:
                return True
            for owner in owners:
                owner_kind = getattr(owner, "kind", None)
                owner_name = getattr(owner, "name", None)
                if owner_kind == "Deployment" and owner_name in deployment_names:
                    return True
                if kind == "pod" and owner_kind == "ReplicaSet" and owner_name in replica_set_names:
                    return True
            return False

        if kind == "endpoints":
            return isinstance(child_name, str) and child_name in service_names
        if kind == "endpointslice":
            service_name = labels.get("kubernetes.io/service-name")
            return isinstance(service_name, str) and service_name in service_names
        return False

    def _observe_generated_children(
        self,
        name: str,
        namespace: str,
        inventory: EndpointResourceInventory,
        pending: list[str],
        errors: list[str],
    ) -> bool:
        """Inventory exact endpoint children once per kind and dependency order."""
        resources_found = False
        matched_replica_sets: list[str] = []
        list_calls: tuple[tuple[str, Callable[[], Any]], ...] = (
            (
                "replicaset",
                partial(
                    self.apps_v1.list_namespaced_replica_set,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            ),
            (
                "pod",
                partial(
                    self.core_v1.list_namespaced_pod,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            ),
            (
                "endpoints",
                partial(
                    self.core_v1.list_namespaced_endpoints,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            ),
            (
                "endpointslice",
                partial(
                    self.discovery_v1.list_namespaced_endpoint_slice,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            ),
        )
        for kind, list_call in list_calls:
            try:
                response = list_call()
            except ApiException as error:
                errors.append(self._cleanup_error("list", kind, name, error))
                continue
            except Exception as error:
                errors.append(self._cleanup_error("list", kind, name, error))
                continue
            items = getattr(response, "items", None)
            if not isinstance(items, (list, tuple)):
                items = ()
            for item in items:
                if not self._generated_child_matches(
                    item,
                    kind,
                    inventory.deployments,
                    inventory.services,
                    tuple(matched_replica_sets),
                ):
                    continue
                metadata = getattr(item, "metadata", None)
                child_name = getattr(metadata, "name", "unknown")
                if kind == "replicaset" and isinstance(child_name, str):
                    matched_replica_sets.append(child_name)
                pending.append(f"{kind}/{child_name}")
                resources_found = True
        return resources_found

    def _delete_resources(
        self,
        name: str,
        namespace: str,
        spec: dict[str, Any] | None = None,
        *,
        expected_lifecycle_id: str | None = None,
    ) -> ResourceCleanupResult:
        """Delete parents and prove all top-level/generated children absent."""
        inventory = self._endpoint_resource_inventory(name)
        autoscaler_cleanup = self._delete_autoscalers(
            inventory.scaled_objects,
            inventory.horizontal_pod_autoscalers,
            namespace,
        )
        pending = list(autoscaler_cleanup.pending)
        errors = list(autoscaler_cleanup.errors)
        resources_found = autoscaler_cleanup.resources_found
        # Parents at this endpoint's names that belong to another endpoint;
        # their pods and endpoint slices are that endpoint's too.
        foreign: set[str] = set()

        for deployment_name in inventory.deployments:
            resources_found |= self._delete_and_confirm(
                kind="deployment",
                resource_name=deployment_name,
                delete_call=partial(
                    self.apps_v1.delete_namespaced_deployment,
                    deployment_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                read_call=partial(
                    self.apps_v1.read_namespaced_deployment,
                    deployment_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                patch_metadata=partial(
                    self.apps_v1.patch_namespaced_deployment,
                    deployment_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                pending=pending,
                errors=errors,
                foreign=foreign,
            )

        for service_name in inventory.services:
            resources_found |= self._delete_and_confirm(
                kind="service",
                resource_name=service_name,
                delete_call=partial(
                    self.core_v1.delete_namespaced_service,
                    service_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                read_call=partial(
                    self.core_v1.read_namespaced_service,
                    service_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                patch_metadata=partial(
                    self.core_v1.patch_namespaced_service,
                    service_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                pending=pending,
                errors=errors,
                foreign=foreign,
            )

        for config_map_name in inventory.config_maps:
            resources_found |= self._delete_and_confirm(
                kind="configmap",
                resource_name=config_map_name,
                delete_call=partial(
                    self.core_v1.delete_namespaced_config_map,
                    config_map_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                read_call=partial(
                    self.core_v1.read_namespaced_config_map,
                    config_map_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                patch_metadata=partial(
                    self.core_v1.patch_namespaced_config_map,
                    config_map_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                pending=pending,
                errors=errors,
            )

        for ingress_name in inventory.legacy_ingresses:
            resources_found |= self._delete_and_confirm(
                kind="ingress",
                resource_name=ingress_name,
                delete_call=partial(
                    self.networking_v1.delete_namespaced_ingress,
                    ingress_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                read_call=partial(
                    self.networking_v1.read_namespaced_ingress,
                    ingress_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                patch_metadata=partial(
                    self.networking_v1.patch_namespaced_ingress,
                    ingress_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                pending=pending,
                errors=errors,
            )

        resources_found |= self._observe_generated_children(
            name,
            namespace,
            replace(
                inventory,
                deployments=tuple(
                    deployment_name
                    for deployment_name in inventory.deployments
                    if f"deployment/{deployment_name}" not in foreign
                ),
                services=tuple(
                    service_name
                    for service_name in inventory.services
                    if f"service/{service_name}" not in foreign
                ),
            ),
            pending,
            errors,
        )

        # A user-named Secret is external and survives. The conventional name
        # is auto-managed only when both labels and immutable provenance match;
        # an ambiguous same-name Secret blocks terminal cleanup.
        mooncake = spec.get("mooncake") if isinstance(spec, dict) else None
        proxy = mooncake.get("proxy") if isinstance(mooncake, dict) else None
        named_secret = proxy.get("admin_api_key_secret") if isinstance(proxy, dict) else None
        generated_secret = inventory.generated_admin_secret
        if named_secret != generated_secret:
            try:
                secret = self.core_v1.read_namespaced_secret(
                    generated_secret,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                )
            except ApiException as error:
                if error.status != 404:
                    errors.append(self._cleanup_error("read", "secret", generated_secret, error))
            except Exception as error:
                errors.append(self._cleanup_error("read", "secret", generated_secret, error))
            else:
                resources_found = True
                if isinstance(expected_lifecycle_id, str) and expected_lifecycle_id:
                    try:
                        owned_secret = self._require_owned_admin_secret(
                            secret,
                            generated_secret,
                            namespace,
                            expected_lifecycle_id,
                        )
                    except AdminApiKeySecretError:
                        errors.append(
                            f"ambiguous secret {generated_secret} is not owned by lifecycle "
                            f"{expected_lifecycle_id}"
                        )
                    else:
                        resources_found |= self._delete_and_confirm(
                            kind="secret",
                            resource_name=generated_secret,
                            delete_call=partial(
                                self.core_v1.delete_namespaced_secret,
                                generated_secret,
                                namespace,
                                _request_timeout=self._k8s_timeout,
                            ),
                            read_call=partial(
                                self.core_v1.read_namespaced_secret,
                                generated_secret,
                                namespace,
                                _request_timeout=self._k8s_timeout,
                            ),
                            patch_metadata=partial(
                                self.core_v1.patch_namespaced_secret,
                                generated_secret,
                                namespace,
                                _request_timeout=self._k8s_timeout,
                            ),
                            pending=pending,
                            errors=errors,
                            observed_resource=owned_secret,
                        )
                else:
                    errors.append(
                        f"ambiguous secret {generated_secret} is not owned by lifecycle unknown"
                    )

        return ResourceCleanupResult(
            pending=tuple(sorted(set(pending))),
            errors=tuple(errors),
            resources_found=resources_found,
        )

    # ------------------------------------------------------------------
    # Metrics
    # ------------------------------------------------------------------

    def get_metrics(self) -> dict[str, Any]:
        """The monitor's counters, exported as gauges at every scrape.

        ``seconds_since_last_progress`` counts from the later of the last
        finished loop iteration and the last step of a running pass, so a
        standby (whose iterations keep finishing) and a long pass that keeps
        progressing both stay below ``liveness_window_seconds``; the liveness
        probe in ``32-inference-monitor.yaml`` fails once it is above.
        """
        now = time.monotonic()
        return {
            "cluster_id": self.cluster_id,
            "region": self.region,
            "running": self._running,
            "reconcile_count": self._reconcile_count,
            "errors_count": self._errors_count,
            "seconds_since_last_pass": now - self._last_loop_completed_at,
            "seconds_since_last_progress": now
            - max(self._last_loop_completed_at, self._pass_progress_at),
            "liveness_window_seconds": self._liveness_window_seconds,
        }


def create_inference_monitor_from_env() -> InferenceMonitor:
    """Create an InferenceMonitor from environment variables."""
    cluster_id = os.getenv("CLUSTER_NAME", "unknown-cluster")
    region = os.getenv("REGION", "unknown-region")
    namespace = os.getenv("INFERENCE_NAMESPACE", "gco-inference")
    interval = int(os.getenv("RECONCILE_INTERVAL_SECONDS", "15"))

    # Enable structured JSON logging for CloudWatch Insights
    configure_structured_logging(
        service_name="inference-monitor",
        cluster_id=cluster_id,
        region=region,
    )

    store = InferenceEndpointStore()  # Uses DYNAMODB_REGION env var, falls back to REGION

    return InferenceMonitor(
        cluster_id=cluster_id,
        region=region,
        store=store,
        namespace=namespace,
        reconcile_interval=interval,
    )


async def main() -> None:
    """Entry point for the inference monitor."""
    monitor = create_inference_monitor_from_env()
    logger.info("Inference monitor initialized: %s", monitor.get_metrics())

    # Expose Prometheus metrics on a dedicated port for the in-cluster
    # observability scrape. A scrape-time collector reflects the monitor's live
    # counters (reconcile_count, errors_count, running), so no push from the
    # reconcile loop is needed. The deployment binds it to pod loopback
    # (METRICS_HOST=127.0.0.1) behind a TLS sidecar that Prometheus scrapes.
    from gco.services.service_metrics import start_metrics_server

    metrics_port = int(os.getenv("METRICS_PORT", "9090"))
    metrics_host = os.getenv("METRICS_HOST", "0.0.0.0")  # container listener
    start_metrics_server(metrics_port, "inference-monitor", monitor.get_metrics, host=metrics_host)

    # Kubernetes stops pods with SIGTERM. This process is PID 1 in its
    # container, and PID 1 receives no kernel-default signal handling — so
    # without an explicit handler SIGTERM was silently ignored, every pod
    # rotation burned the full terminationGracePeriodSeconds, and the kubelet
    # SIGKILLed the monitor mid-reconcile (exit 137). The handler stops the
    # monitor: a pass in progress finishes the endpoint it is reconciling and
    # starts no other, the monitor releases its leader Lease so the standby
    # takes over on its next attempt, and the process exits 0.
    shutdown_requested = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_sigterm() -> None:
        logger.info("SIGTERM received; stopping inference monitor after current cycle")
        shutdown_requested.set()
        monitor.stop()

    try:
        loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
    except NotImplementedError:
        # Non-POSIX event loops (Windows dev environments running the unit
        # suite) don't support loop signal handlers; in the Linux container
        # this always succeeds.
        logger.debug("Event loop does not support signal handlers; skipping SIGTERM hook")

    try:
        while not shutdown_requested.is_set():
            try:
                await monitor.start()
            except KeyboardInterrupt:
                logger.info("Shutting down inference monitor")
                monitor.stop()
                break
            except Exception as e:
                logger.error("Monitor crashed, restarting in 10s: %s", e, exc_info=True)
                monitor.stop()
                monitor._running = False
                await asyncio.sleep(10)
        logger.info("Inference monitor exited cleanly")
    finally:
        with contextlib.suppress(NotImplementedError, ValueError):
            loop.remove_signal_handler(signal.SIGTERM)


if __name__ == "__main__":
    asyncio.run(main())
