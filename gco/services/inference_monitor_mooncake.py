"""Reconciliation of endpoints whose spec carries a ``mooncake`` block.

Materializes a disaggregated, store or ``both`` topology in dependency order:
resolve the in-Region addresses, confirm they stay inside the Region, wait for
the shared master, render the transport ConfigMap, then the role Deployments,
their autoscalers, the role Services and the PD proxy, and last the
role-keyed Region status.
"""

import json
import os
import re
from dataclasses import dataclass, field
from functools import partial
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from kubernetes import client

from gco.k8s_objects import present
from gco.services.inference_monitor_autoscaling import AutoscalingMixin
from gco.services.inference_monitor_base import ResourceCleanupResult, logger
from gco.services.inference_monitor_deployments import _rolled_out_ready_replicas
from gco.services.inference_monitor_mooncake_config import (
    _WORKER_ROLES_BY_MODE,
    MOONCAKE_CONFIG_DIGEST_ANNOTATION,
    MOONCAKE_MASTER_RPC_PORT,
    MOONCAKE_MASTER_SERVICE,
    MOONCAKE_METADATA_PORT,
    apply_efa_scheduling,
    build_kv_transfer_config,
    mooncake_config_digest,
    render_mooncake_config,
)
from gco.services.inference_monitor_mooncake_master import MooncakeMasterMixin
from gco.services.inference_monitor_pd_proxy import (
    AdminApiKeySecretError,
    PdProxyMixin,
    _pd_proxy_replicas,
)
from gco.services.inference_monitor_status import RegionStatusMixin
from gco.services.inference_monitor_tls import EndpointTLSMixin, _tls_proxy_config_map_name

# Regional configuration keys through which the in-region deployment supplies
# the shared master's address. The store cannot be wired without an own-region
# master address, so a store-bearing endpoint defers configuration when the
# master address is absent or blank. The metadata server defaults to the master
# host on the metadata port when not supplied explicitly.
MOONCAKE_MASTER_ADDRESS_ENV = "MOONCAKE_MASTER_ADDRESS"
MOONCAKE_METADATA_SERVER_ENV = "MOONCAKE_METADATA_SERVER"


# Object-key prefix under which cold-tier KV objects are written in the
# general-purpose regional bucket. Mirrors the value the regional stack and the
# `gco inference populate-kv` upload surface use; kept local so the monitor
# needs no infrastructure (CDK) imports at runtime.
MOONCAKE_COLD_TIER_KEY_PREFIX = "mooncake-kv"

# SSM namespace suffix publishing the always-on general-purpose regional
# bucket's discovery values for a region. The full namespace is
# ``/<project_name>/regional-shared-bucket`` (see
# ``constants.regional_shared_ssm_parameter_prefix``); the monitor builds it at
# runtime from the injected ``PROJECT_NAME`` env var rather than importing the
# CDK constant, so it needs no infrastructure imports at runtime. Kept as a
# suffix constant so the ``/name``, ``/arn``, ``/region`` contract stays in one
# place. See ``_regional_shared_ssm_parameter_prefix``.
REGIONAL_SHARED_SSM_PARAMETER_SUFFIX = "regional-shared-bucket"


def _regional_shared_ssm_parameter_prefix() -> str:
    """Return this deployment's regional-shared-bucket SSM namespace.

    Built from the ``PROJECT_NAME`` environment variable (default ``"gco"``)
    so the monitor reads the same project-scoped path the regional stack
    writes (``/<project_name>/regional-shared-bucket``). Mirrors
    ``constants.regional_shared_ssm_parameter_prefix`` without importing CDK.
    """
    project_name = os.environ.get("PROJECT_NAME", "gco")
    return f"/{project_name}/{REGIONAL_SHARED_SSM_PARAMETER_SUFFIX}"


# Matches an AWS region identifier embedded in an external host, e.g.
# ``us-east-1``, ``eu-west-2``, ``ap-southeast-1``, ``us-gov-west-1``: a known
# partition prefix, a compass direction, and a number, so endpoint-like words
# such as ``my-llama-3`` or ``pd-test-2`` are not mistaken for regions. KV
# transfer over RoCE is intra-region, so any address a topology wires to must
# resolve to the monitor's own region; an embedded token naming a different
# region marks the address as out-of-region. In-cluster names (a bare Service
# name or a ``.svc`` name) are region-local by construction and are classified
# before any token is looked for.
_REGION_TOKEN_PATTERN = re.compile(
    r"\b(?:us-gov|us|eu|ap|sa|ca|me|af|il|mx|cn)-"
    r"(?:east|west|north|south|central|northeast|southeast|northwest|southwest)-\d+\b"
)


@dataclass
class RegionServicesResolution:
    """Outcome of resolving the in-region service addresses an endpoint needs.

    ``render_mooncake_config`` consumes already-resolved values via a
    ``region_services`` dict; this carries that dict together with the signals
    a reconcile pass acts on:

    - ``region_services`` is the resolved dict to render with, or ``None`` when
      rendering must be skipped.
    - ``render_skipped`` is set when the store is enabled but the own-region
      master address is not configured: the existing endpoint configuration is
      left untouched and ``store_master_unresolved`` records why.
    - ``cold_tier_unresolved`` is set when the cold tier was requested but the
      own-region general-purpose bucket could not be resolved; the cold tier is
      dropped while the hot-path store keeps operating, and ``error`` explains
      the condition.
    """

    region_services: dict[str, Any] | None = None
    render_skipped: bool = False
    store_master_unresolved: bool = False
    cold_tier_unresolved: bool = False
    error: str | None = None


@dataclass
class RegionalScopeResolution:
    """Outcome of confirming a disaggregated topology stays inside one region.

    KV cache transfer over RoCE cannot cross a region boundary, so every
    ``MooncakeConnector`` peer address and the ``master_server_address`` a
    topology wires to must resolve to the monitor's own region. An endpoint
    that targets several regions runs one independent topology per region; each
    region's monitor reconciles only its own topology and confirms that
    topology's addresses never escape the region.

    - ``in_region`` is ``True`` only when every resolved address belongs to the
      monitor's own region. While it is ``True`` the caller may materialize the
      topology's role Deployments.
    - ``peer_addresses`` lists the addresses that were resolved and checked, in
      a stable order, so callers and logs can show exactly what was wired.
    - ``state`` is the endpoint state to report. It is ``"failed"`` when an
      out-of-region address is detected and ``None`` when the topology is
      wholly in-region.
    - ``error`` describes the cross-region boundary violation — which addresses
      resolved to which other regions — when one is found, and is ``None``
      otherwise. When a violation is reported the caller materializes no role
      Deployments and leaves any previously materialized resources unchanged.
    """

    in_region: bool = True
    peer_addresses: list[str] = field(default_factory=list)
    state: str | None = None
    error: str | None = None


class RoleStatusReport(NamedTuple):
    """The region status :meth:`InferenceMonitor._report_role_status` wrote.

    ``rollout_complete`` is false while a role (or the PD proxy) still has
    fewer Ready pods of its current template than its floor: the region may
    serve from the previous template's pods, but the change is not applied.
    """

    state: str
    rollout_complete: bool


class MooncakeMixin(
    EndpointTLSMixin, MooncakeMasterMixin, PdProxyMixin, AutoscalingMixin, RegionStatusMixin
):
    """Reconciles the Mooncake topology of one endpoint in one Region."""

    @staticmethod
    def _desired_roles(mode: str | None) -> list[str]:
        """Return the worker roles a mode materializes, in a stable order.

        Disaggregated and ``both`` modes split work across ``prefill`` then
        ``decode``; store mode runs a single ``kv_both`` instance under the
        ``single`` role. The order is fixed so role creation and status
        reporting are deterministic across passes.
        """
        roles = _WORKER_ROLES_BY_MODE.get(mode, set()) if isinstance(mode, str) else set()
        return [role for role in ("prefill", "decode", "single") if role in roles]

    @staticmethod
    def _needs_shared_master(mooncake: dict[str, Any]) -> bool:
        """Whether the endpoint depends on the shared per-region master.

        The store-bearing modes (``store`` and ``both``) always reach the
        master for KV metadata, and any endpoint transferring over RDMA reaches
        the master's built-in metadata server for the connector handshake. A
        disaggregated endpoint transferring over TCP needs no master.
        """
        mode = mooncake.get("mode")
        if mode in ("store", "both"):
            return True
        transfer = mooncake.get("transfer") or {}
        return bool(transfer.get("protocol", "rdma") == "rdma")

    def _ensure_mooncake_configmap(self, name: str, ns: str, cfg: dict[str, Any]) -> None:
        """Create or update the shared transport ConfigMap for an endpoint.

        The rendered transport settings (the dict produced by
        :func:`render_mooncake_config`) are written to a ConfigMap named
        ``{name}-mooncake`` under the ``mooncake.json`` key, which each role pod
        mounts at the configured path. Creation is idempotent: an existing
        ConfigMap is patched to the desired contents so a transport change on
        the spec propagates on the next pass.
        """
        cm_name = f"{name}-mooncake"
        config_map = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(
                name=cm_name,
                namespace=ns,
                labels=self._owned_labels(
                    {"app": name, "project": "gco", "gco.io/type": "inference"}
                ),
                annotations=self._provenance_annotations(),
            ),
            data={"mooncake.json": json.dumps(cfg, sort_keys=True)},
        )
        read_config_map = partial(
            self.core_v1.read_namespaced_config_map,
            cm_name,
            ns,
            _request_timeout=self._k8s_timeout,
        )
        delete_config_map = partial(
            self.core_v1.delete_namespaced_config_map,
            cm_name,
            ns,
            _request_timeout=self._k8s_timeout,
        )

        def create() -> None:
            self.core_v1.create_namespaced_config_map(
                ns, config_map, _request_timeout=self._k8s_timeout
            )
            self._confirm_created_resource(
                kind="configmap",
                resource_name=cm_name,
                read_resource=read_config_map,
                delete_resource=delete_config_map,
            )

        existing = self._read_or_create(read_config_map, create)
        if existing is None:
            logger.info("Created mooncake config map %s/%s", ns, cm_name)
            return
        existing = self._authorize_resource(
            existing,
            kind="configmap",
            resource_name=cm_name,
            patch_metadata=partial(
                self.core_v1.patch_namespaced_config_map,
                cm_name,
                ns,
                _request_timeout=self._k8s_timeout,
            ),
            read_resource=read_config_map,
            delete_resource=delete_config_map,
        )
        _metadata, _annotations, _uid, resource_version = self._object_metadata(existing)
        present(config_map.metadata, "config_map.metadata").resource_version = resource_version
        self._assert_mutation_authority()
        self.core_v1.patch_namespaced_config_map(
            cm_name, ns, config_map, _request_timeout=self._k8s_timeout
        )
        logger.info("Updated mooncake config map %s/%s", ns, cm_name)

    def _ensure_role_deployment(
        self,
        name: str,
        ns: str,
        spec: dict[str, Any],
        role: str,
        *,
        config_digest: str | None = None,
    ) -> tuple[int, int, bool]:
        """Ensure one role target has its static or restart-seed capacity.

        Existing autoscaled targets normally retain controller ownership, but a
        manually stopped zero target is seeded to the role minimum before its
        autoscaler is reapplied. Static roles always converge to topology.

        An existing role whose model container runs another image than the
        spec's (``gco inference update-image``) is patched onto it with the
        same compare-and-swap the classic Deployment uses.

        Args:
            config_digest: Digest of the ``mooncake.json`` the role must run
                with (see :func:`mooncake_config_digest`). A new Deployment is
                stamped with it; an existing one whose pod template carries a
                different digest is patched so its pods roll onto the
                re-rendered configuration. ``None`` leaves the template alone.
        """
        mooncake = spec.get("mooncake") or {}
        deploy_name = name if role == "single" else f"{name}-{role}"
        desired = self._replica_count_for_role(mooncake, role)

        deployment = self._get_deployment(deploy_name, ns)
        if deployment is None:
            self._create_role_deployment(name, ns, spec, role, config_digest=config_digest)
            return 0, desired, False

        # Role Deployments created before the TLS sidecar existed gain it in
        # place (the PD proxy and kube-proxy only reach the role through it).
        sidecar_patched = self._converge_endpoint_tls_proxy(
            deploy_name,
            ns,
            deployment,
            config_map_name=_tls_proxy_config_map_name(name),
            fallback_port=spec.get("port", 8000),
        )
        # One pod-template change per pass: the sidecar patch above already
        # moved the resourceVersion, so a config digest change waits for the
        # next pass, and an image change waits for both.
        template_patched = sidecar_patched
        if config_digest is not None and not template_patched:
            template_patched = self._converge_mooncake_config_digest(
                deploy_name, ns, deployment, config_digest
            )
        current_image = self._get_deployment_image(deployment)
        desired_image = self._resolve_image_for_region(spec) if spec.get("image") else ""
        if (
            not template_patched
            and current_image
            and desired_image
            and current_image != desired_image
        ):
            logger.info(
                "Updating role deployment %s/%s image: %s → %s",
                ns,
                deploy_name,
                current_image,
                desired_image,
            )
            self._update_deployment_image(deploy_name, ns, desired_image)

        autoscaling = mooncake.get("autoscaling") or {}
        role_autoscaling = autoscaling.get(role)
        autoscaled = (
            bool(autoscaling.get("enabled"))
            and role in ("prefill", "decode")
            and isinstance(role_autoscaling, dict)
        )
        current = deployment.spec.replicas or 0
        restarted = autoscaled and current == 0
        if (not autoscaled and current != desired) or restarted:
            logger.info(
                "Scaling role deployment %s/%s: %d → %d",
                ns,
                deploy_name,
                current,
                desired,
            )
            self._scale_deployment(deploy_name, ns, desired)

        status = getattr(deployment, "status", None)
        ready = int(getattr(status, "ready_replicas", 0) or 0) if status else 0
        return ready, desired, restarted

    @staticmethod
    def _deployment_replicas(deployment: Any, configured: int) -> tuple[int, int]:
        """Ready and desired replicas of ``deployment`` (``configured`` without a spec count)."""
        status = getattr(deployment, "status", None) if deployment else None
        ready = int(getattr(status, "ready_replicas", 0) or 0) if status else 0
        deployment_spec = getattr(deployment, "spec", None) if deployment else None
        observed_desired = getattr(deployment_spec, "replicas", None)
        return ready, int(observed_desired) if observed_desired is not None else configured

    def _report_role_status(
        self,
        name: str,
        ns: str,
        mooncake: dict[str, Any],
        region_services: dict[str, Any],
        endpoint: dict[str, Any] | None = None,
        *,
        cold_tier_error: str | None = None,
    ) -> RoleStatusReport:
        """Write the role-keyed region status for a Mooncake endpoint.

        For split topologies the status carries a ``roles`` map of observed and
        desired replica counts per role and a ``proxy`` entry with the same
        counts for the prefill-decode proxy, the only way requests reach the
        roles; for store-bearing endpoints it carries
        a ``store`` sub-status with the master's readiness and address. The flat
        ``replicas_ready`` / ``replicas_desired`` fields are also populated with
        the totals so consumers that only read the flat shape still see motion.

        When the endpoint asked for the cold tier, the ``store`` sub-status also
        reports whether it is active (``cold_tier.enabled``) and the resolved
        ``s3_uri``; an unresolved own-region bucket surfaces as
        ``cold_tier.enabled: false`` with ``cold_tier_error`` as the reason, so
        ``gco inference status`` shows that the hot-path store is serving
        without its S3 tier instead of hiding the downgrade.

        Readiness counts every Ready pod, so a region keeps serving from the
        previous template's pods through a rolling update (after
        ``update-image`` or a ``configure-store`` roll). Whether the update is
        done counts only pods of each Deployment's current template, as for a
        classic endpoint: until they meet the floor, a running region reports
        ``rollout_complete: false`` and the endpoint is not promoted.

        Args:
            cold_tier_error: Why the cold tier was dropped this pass, or
                ``None`` when it resolved (or was not requested).

        Returns:
            The reported state, ``"running"`` once every desired role replica
            (and, when applicable, the proxy's configured replicas and the
            master) is Ready, otherwise ``"creating"``, and whether pods of the
            current templates meet the same floors.
        """
        mode = mooncake.get("mode")
        roles = self._desired_roles(mode)
        extra: dict[str, Any] = {}
        total_ready = 0
        total_desired = 0
        all_ready = True
        rollout_complete = True

        if mode in ("disaggregated", "both"):
            roles_block: dict[str, Any] = {}
            for role in ("prefill", "decode"):
                if role not in roles:
                    continue
                configured_floor = self._replica_count_for_role(mooncake, role)
                role_deployment = self._get_deployment(f"{name}-{role}", ns)
                ready, desired = self._deployment_replicas(role_deployment, configured_floor)
                roles_block[role] = {"ready": ready, "desired": desired}
                total_ready += ready
                total_desired += desired
                if ready < configured_floor:
                    all_ready = False
                if _rolled_out_ready_replicas(role_deployment) < configured_floor:
                    rollout_complete = False
            extra["roles"] = roles_block
            # Requests reach a split endpoint only through its prefill-decode
            # proxy, so Ready roles alone do not make it serve.
            proxy_floor = _pd_proxy_replicas(mooncake)
            proxy_deployment = self._get_deployment(f"{name}-proxy", ns)
            proxy_ready, proxy_desired = self._deployment_replicas(proxy_deployment, proxy_floor)
            extra["proxy"] = {"ready": proxy_ready, "desired": proxy_desired}
            if proxy_ready < proxy_floor:
                all_ready = False
            if _rolled_out_ready_replicas(proxy_deployment) < proxy_floor:
                rollout_complete = False
        else:
            # Store mode runs a single kv_both Deployment under the endpoint name.
            configured_floor = self._replica_count_for_role(mooncake, "single")
            single_deployment = self._get_deployment(name, ns)
            ready, desired = self._deployment_replicas(single_deployment, configured_floor)
            total_ready += ready
            total_desired += desired
            if ready < configured_floor:
                all_ready = False
            if _rolled_out_ready_replicas(single_deployment) < configured_floor:
                rollout_complete = False

        store = mooncake.get("store") or {}
        if store.get("enabled"):
            master_ready = self._mooncake_master_ready_replicas(ns) >= 1
            store_status: dict[str, Any] = {
                "ready": master_ready,
                "master": region_services.get("master_server_address"),
            }
            if store.get("cold_tier_enabled") is True:
                cold_tier_s3_uri = region_services.get("cold_tier_s3_uri")
                cold_tier_status: dict[str, Any] = {
                    "enabled": bool(cold_tier_s3_uri),
                    "s3_uri": cold_tier_s3_uri,
                }
                if cold_tier_error:
                    cold_tier_status["error"] = cold_tier_error
                store_status["cold_tier"] = cold_tier_status
            extra["store"] = store_status
            if not master_ready:
                all_ready = False

        state = "running" if all_ready and total_desired > 0 else "creating"
        if state == "running" and not rollout_complete:
            extra["rollout_complete"] = False
        status_conditions = self._status_write_conditions(endpoint or {})
        self.store.update_region_status(
            name,
            self.region,
            state,
            replicas_ready=total_ready,
            replicas_desired=total_desired,
            extra=extra or None,
            **status_conditions,
        )
        return RoleStatusReport(state, rollout_complete)

    async def _reconcile_mooncake(
        self,
        name: str,
        ns: str,
        spec: dict[str, Any],
        endpoint: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Reconcile an endpoint whose spec carries a ``mooncake`` block.

        Returns ``None`` when the spec carries no ``mooncake`` block, signalling
        the caller to take the single-Deployment path: one Deployment at the
        configured replica count and one internal ClusterIP Service, with no role
        split, proxy, autoscaler, shared-master dependency, endpoint Ingress,
        Gateway, or HTTPRoute. The shared platform route remains unchanged.

        With a ``mooncake`` block present, the topology is materialized in
        dependency order, and the shared ConfigMap and master are laid down
        before any role pod, the roles before the front-end, and the front-end
        before status is written:

        1. Resolve the in-region addresses (master, metadata, optional cold
           tier). When the store is enabled but no own-region master is
           configured, nothing further is materialized; the existing
           configuration is left unchanged and the endpoint is reported as
           still coming up with the unresolved-master reason.
        2. Confirm every wired address stays inside the monitor's own region. A
           cross-region address fails the endpoint and materializes nothing,
           leaving any prior resources in place.
        3. Gate dependent pods on the shared per-region master, which also lays
           down the intra-namespace allow rules. While the master is not Ready,
           or if it could not be created, nothing further is materialized and
           the endpoint is reported as still coming up.
        4. Render and apply the shared transport ConfigMap.
        5. Materialize each role Deployment: prefill and decode for
           disaggregated and both modes, a single ``kv_both`` Deployment for
           store mode.
        6. Materialize each present role's autoscaler when autoscaling is on.
        7. Front disaggregated and both modes with the proxy and its internal
           ClusterIP Service; give store mode an internal ClusterIP Service.
           Public traffic remains on the shared ``gco-system/gco-gateway``
           HTTPRoute from ``/inference`` to ``gco-system/inference-proxy``.
        8. Write the role-keyed region status.

        Returns:
            An action record describing what the pass did, or ``None`` when the
            spec carries no ``mooncake`` block.
        """
        mooncake = spec.get("mooncake")
        if not mooncake:
            return None

        status_conditions = self._status_write_conditions(endpoint)
        mode = mooncake.get("mode")

        # Step 1: resolve in-region addresses. A store without an own-region
        # master is left untouched and reported as still coming up.
        services = self._resolve_region_services(name, mooncake)
        if services.render_skipped:
            self.store.update_region_status(
                name,
                self.region,
                "creating",
                error=services.error,
                **status_conditions,
            )
            return {
                "action": "reconcile_mooncake",
                "endpoint": name,
                "deferred": "store_master_unresolved",
            }

        region_services = services.region_services or {}

        # Step 2: keep the topology inside its own region.
        scope = self._resolve_regional_scope(name, ns, spec, region_services)
        if not scope.in_region:
            self.store.update_region_status(
                name,
                self.region,
                scope.state or "failed",
                error=scope.error,
                **status_conditions,
            )
            return {
                "action": "reconcile_mooncake",
                "endpoint": name,
                "failed": "cross_region_boundary",
            }

        # Step 3: gate dependent pods on the shared master (and its allow
        # rules). This is also where the master itself is created if absent.
        if self._needs_shared_master(mooncake):
            gate = self._gate_on_mooncake_master(name, ns, spec)
            if not gate.proceed:
                self.store.update_region_status(
                    name,
                    self.region,
                    gate.state or "creating",
                    error=gate.error,
                    **status_conditions,
                )
                return {
                    "action": "reconcile_mooncake",
                    "endpoint": name,
                    "deferred": "master_not_ready",
                }

        # Step 4: shared transport ConfigMap, applied once before role pods,
        # together with the TLS sidecar program every role and proxy pod runs.
        cfg = render_mooncake_config(mooncake, region_services)
        self._ensure_mooncake_configmap(name, ns, cfg)
        self._ensure_tls_proxy_configmap(name, ns)
        # Role pods start with the file they mount, so a re-render must roll
        # them (digest stamped on the pod template). A degraded render — the
        # cold tier dropped because its bucket did not resolve this pass — is
        # not rolled out: that would flap pods on a transient lookup failure.
        config_digest = None if services.cold_tier_unresolved else mooncake_config_digest(cfg)

        # Steps 5-6: converge ownership before creating/scaling any role
        # Deployment. This is the same recreate/handoff barrier used by classic
        # endpoints, extended to prefill/decode and stale topology roles.
        desired_roles = self._desired_roles(mode)
        ownership_results = [
            self._delete_autoscalers(
                (name,),
                (name, f"keda-hpa-{name}"),
                ns,
            )
        ]
        for role in ("prefill", "decode"):
            role_name = f"{name}-{role}"
            if role in desired_roles:
                ownership_results.append(
                    self._reconcile_role_autoscaler(
                        name,
                        ns,
                        spec,
                        role,
                        apply_desired=False,
                    )
                )
            else:
                ownership_results.append(
                    self._delete_autoscalers(
                        (role_name,),
                        (role_name, f"keda-hpa-{role_name}"),
                        ns,
                    )
                )
        ownership = self._merge_cleanup_results(*ownership_results)
        if not ownership.complete:
            ready_total = 0
            desired_total = 0
            for role in desired_roles:
                deploy_name = name if role == "single" else f"{name}-{role}"
                deployment = self._get_deployment(deploy_name, ns)
                deployment_status = getattr(deployment, "status", None)
                deployment_spec = getattr(deployment, "spec", None)
                ready_total += int(getattr(deployment_status, "ready_replicas", 0) or 0)
                desired_total += int(getattr(deployment_spec, "replicas", 0) or 0)
            status_kwargs: dict[str, Any] = {}
            if ownership.error_message:
                status_kwargs["error"] = ownership.error_message
            self.store.update_region_status(
                name,
                self.region,
                "updating",
                replicas_ready=ready_total,
                replicas_desired=desired_total,
                **status_conditions,
                **status_kwargs,
            )
            return {
                "action": "reconcile_mooncake_autoscaler",
                "endpoint": name,
                "cleanup_complete": False,
            }

        role_ready_total = 0
        role_desired_total = 0
        for role in desired_roles:
            ready, desired, _restarted = self._ensure_role_deployment(
                name, ns, spec, role, config_digest=config_digest
            )
            role_ready_total += ready
            role_desired_total += desired

        owner_verifications: list[ResourceCleanupResult] = []
        for role in ("prefill", "decode"):
            role_config = self._role_autoscaling_config(spec, role)
            if role not in desired_roles or role_config is None:
                continue
            self._create_role_hpa(name, ns, spec, role)
            target_name = f"{name}-{role}"
            metrics_config = role_config.get("metrics", [{"type": "cpu", "target": 70}])
            hpa_name = (
                f"keda-hpa-{target_name}"
                if self._metrics_require_keda(metrics_config)
                else target_name
            )
            owner_verifications.append(self._verify_hpa_owner(hpa_name, ns, target_name))
        verified_owners = self._merge_cleanup_results(*owner_verifications)
        if not verified_owners.complete:
            verification_status_kwargs: dict[str, Any] = {}
            if verified_owners.error_message:
                verification_status_kwargs["error"] = verified_owners.error_message
            self.store.update_region_status(
                name,
                self.region,
                "updating",
                replicas_ready=role_ready_total,
                replicas_desired=role_desired_total,
                **status_conditions,
                **verification_status_kwargs,
            )
            return {
                "action": "reconcile_mooncake_autoscaler",
                "endpoint": name,
                "cleanup_complete": False,
            }

        # Step 7: front-end. Disaggregated and both run behind the proxy; store
        # exposes its single Deployment directly.
        if mode in ("disaggregated", "both"):
            # Per-role Services so the proxy can address prefill and decode by
            # stable in-cluster DNS. Routing through a Service means kube-proxy
            # load-balances across only the Ready pods of each role, which is
            # what gives the proxy ready-only decode routing for free. Each
            # Service publishes only its pods' TLS sidecar port.
            for role in desired_roles:
                self._create_role_service(name, ns, role)
            try:
                self._create_pd_proxy(name, ns, spec, endpoint)
            except AdminApiKeySecretError as e:
                logger.error("Proxy for endpoint %s in %s not started: %s", name, ns, e)
                self.store.update_region_status(
                    name,
                    self.region,
                    "failed",
                    error=str(e),
                    **status_conditions,
                )
                return {
                    "action": "reconcile_mooncake",
                    "endpoint": name,
                    "failed": "admin_api_key",
                }
        else:
            self._create_service(name, ns, spec)

        # Step 8: role-keyed status, then the same deploying -> running
        # promotion the classic path performs. Without it a Mooncake endpoint
        # would report ``deploying`` forever despite Ready role pods (the
        # inference proxy still serves a region whose own status is running).
        report = self._report_role_status(
            name,
            ns,
            mooncake,
            region_services,
            endpoint,
            cold_tier_error=services.error if services.cold_tier_unresolved else None,
        )
        self._promote_deploying_endpoint(
            name, endpoint, report.state, rollout_complete=report.rollout_complete
        )
        return {"action": "reconcile_mooncake", "endpoint": name, "state": report.state}

    def _replica_count_for_role(self, mooncake: dict[str, Any], role: str) -> int:
        """Resolve the materialized replica count for a role.

        When per-role autoscaling is enabled and supplies a ``min_replicas``
        for the role, the role Deployment is materialized at that lower bound so
        the autoscaler owns the count from there. Otherwise the count comes from
        the topology: ``topology.prefill`` for prefill and ``topology.decode``
        for decode. The single store instance is always one replica.
        """
        autoscaling = mooncake.get("autoscaling") or {}
        if autoscaling.get("enabled") and role in ("prefill", "decode"):
            role_cfg = autoscaling.get(role) or {}
            min_replicas = role_cfg.get("min_replicas")
            if isinstance(min_replicas, int) and not isinstance(min_replicas, bool):
                return min_replicas

        topology = mooncake.get("topology") or {}
        if role == "prefill":
            return int(topology.get("prefill", 1))
        if role == "decode":
            return int(topology.get("decode", 1))
        # Single store instance: kv_both runs as one replica.
        return 1

    def _create_role_deployment(
        self,
        name: str,
        ns: str,
        spec: dict[str, Any],
        role: str,
        *,
        config_digest: str | None = None,
    ) -> None:
        """Materialize one role Deployment for a Mooncake endpoint.

        Disaggregated and ``both`` modes split work across ``{name}-prefill``
        and ``{name}-decode``; store mode runs a single ``{name}`` instance with
        the ``kv_both`` role. The role's ``--kv-transfer-config`` is attached to
        the vLLM container, EFA scheduling is applied when transfer runs over
        RDMA, and the replica count is taken from the topology (or the
        autoscaling lower bound when that is enabled).

        Args:
            name: The endpoint name.
            ns: The namespace to materialize into.
            spec: The endpoint spec; ``spec["mooncake"]`` selects the mode and
                topology.
            role: One of ``"prefill"``, ``"decode"``, or ``"single"``.
            config_digest: Digest of the rendered ``mooncake.json`` the pods
                start with, stamped on the pod template as
                :data:`MOONCAKE_CONFIG_DIGEST_ANNOTATION` so a later
                re-render is detected and rolled out.
        """
        mooncake = spec.get("mooncake") or {}

        # The store's single instance keeps the endpoint name; prefill and decode
        # are suffixed so Services and autoscalers can target each role.
        deploy_name = name if role == "single" else f"{name}-{role}"

        kv_transfer_config = build_kv_transfer_config(mooncake, role)
        replicas = self._replica_count_for_role(mooncake, role)

        deployment = self._build_inference_deployment_object(
            name=name,
            deploy_name=deploy_name,
            app_label=deploy_name,
            namespace=ns,
            spec=spec,
            replicas=replicas,
            extra_args=["--kv-transfer-config", kv_transfer_config],
            extra_labels={"gco.io/role": role},
        )

        # Land role pods on the EFA fabric when KV transfer runs over RDMA,
        # preserving the GPU asks already built into the pod.
        template = deployment.spec.template
        apply_efa_scheduling(mooncake, present(template.spec, "deployment.spec.template.spec"))
        if config_digest is not None:
            template_metadata = present(template.metadata, "deployment.spec.template.metadata")
            template_metadata.annotations = {
                **(template_metadata.annotations or {}),
                MOONCAKE_CONFIG_DIGEST_ANNOTATION: config_digest,
            }

        self._assert_mutation_authority()
        self.apps_v1.create_namespaced_deployment(
            ns, deployment, _request_timeout=self._k8s_timeout
        )
        self._confirm_created_resource(
            kind="deployment",
            resource_name=deploy_name,
            read_resource=partial(
                self.apps_v1.read_namespaced_deployment,
                deploy_name,
                ns,
                _request_timeout=self._k8s_timeout,
            ),
            delete_resource=partial(
                self.apps_v1.delete_namespaced_deployment,
                deploy_name,
                ns,
                _request_timeout=self._k8s_timeout,
            ),
        )
        logger.info("Created role deployment %s/%s (role=%s)", ns, deploy_name, role)

    def _converge_mooncake_config_digest(
        self,
        deploy_name: str,
        namespace: str,
        deployment: Any,
        config_digest: str,
    ) -> bool:
        """Roll a Mooncake role Deployment onto a re-rendered ``mooncake.json``.

        The connectors read the mounted configuration once at start-up, so a
        ConfigMap re-render after ``configure-store`` (or any transport change)
        would otherwise never reach running pods. When the pod template's
        :data:`MOONCAKE_CONFIG_DIGEST_ANNOTATION` differs from ``config_digest``
        (including Deployments created before the annotation existed) the
        template annotation is patched, which starts an ordinary rolling update
        onto pods that mount the current file. The observed resourceVersion makes
        the patch a compare-and-swap.

        Returns:
            ``True`` when the Deployment was patched.
        """
        template = getattr(getattr(deployment, "spec", None), "template", None)
        raw_annotations = getattr(getattr(template, "metadata", None), "annotations", None)
        annotations = dict(raw_annotations) if isinstance(raw_annotations, dict) else {}
        if annotations.get(MOONCAKE_CONFIG_DIGEST_ANNOTATION) == config_digest:
            return False
        _metadata, _annotations, _uid, resource_version = self._object_metadata(deployment)
        body: dict[str, Any] = {
            "spec": {
                "template": {
                    "metadata": {"annotations": {MOONCAKE_CONFIG_DIGEST_ANNOTATION: config_digest}}
                }
            }
        }
        if resource_version:
            body["metadata"] = {"resourceVersion": resource_version}
        self._assert_mutation_authority()
        self.apps_v1.patch_namespaced_deployment(
            deploy_name,
            namespace,
            body=body,
            _request_timeout=self._k8s_timeout,
        )
        logger.info(
            "Rolled deployment %s/%s onto re-rendered mooncake.json (%s)",
            namespace,
            deploy_name,
            config_digest[:12],
        )
        return True

    # ------------------------------------------------------------------
    # In-region service resolution (master address + cold-tier bucket)
    # ------------------------------------------------------------------

    def _resolve_region_services(
        self, name: str, mooncake: dict[str, Any]
    ) -> RegionServicesResolution:
        """Resolve the in-region addresses an endpoint's ``mooncake.json`` needs.

        Everything an endpoint wires to is resolved for the monitor's own
        region from regional configuration — never from values typed into the
        endpoint spec:

        - The shared master's RPC address comes from regional configuration. It
          is required whenever the store is enabled. When the store is enabled
          and no own-region master address is configured, rendering is skipped
          and the existing endpoint configuration is left unchanged; the result
          records the unresolved-master condition so the caller can report it.
        - The metadata server defaults to the master host on the metadata port
          unless regional configuration supplies one explicitly.
        - When the cold tier is opted in (``store.cold_tier_enabled`` is the
          boolean ``True``), the cold-tier object-store URI is resolved to the
          own-region general-purpose regional bucket from that region's
          ``/name`` discovery value. Any cold-tier bucket URI in the spec is
          ignored. Whether the endpoint writes to the cold tier is governed
          solely by the per-endpoint flag, independent of the always-on bucket.
          When the bucket cannot be resolved (the region's stack is not yet
          deployed), the cold tier is dropped and the condition is recorded,
          while the hot-path store stays configured.

        Args:
            name: The endpoint name, used to scope the cold-tier object key.
            mooncake: The ``spec["mooncake"]`` block.

        Returns:
            A :class:`RegionServicesResolution` carrying the resolved
            ``region_services`` dict and any skip/unresolved signals.
        """
        store = mooncake.get("store", {})
        store_enabled = bool(store.get("enabled"))

        master_address = os.environ.get(MOONCAKE_MASTER_ADDRESS_ENV, "").strip()

        # The store needs an own-region master. It is a fixed in-cluster Service
        # the monitor itself provisions per region (mooncake-master:50051), so
        # when no override is set in the environment, default to that Service
        # rather than deferring — the address is known by construction. An
        # operator may still override it via MOONCAKE_MASTER_ADDRESS.
        if store_enabled and not master_address:
            master_address = f"{MOONCAKE_MASTER_SERVICE}:{MOONCAKE_MASTER_RPC_PORT}"

        region_services: dict[str, Any] = {
            "metadata_server": self._metadata_server_url(master_address),
        }
        if store_enabled:
            region_services["master_server_address"] = master_address

        result = RegionServicesResolution(region_services=region_services)

        # Cold tier is opt-in per endpoint. The bucket is always resolved for
        # the monitor's own region; any URI supplied in the spec is ignored.
        if store_enabled and store.get("cold_tier_enabled") is True:
            bucket = self._resolve_regional_shared_bucket()
            if bucket:
                region_services["cold_tier_s3_uri"] = (
                    f"s3://{bucket}/{MOONCAKE_COLD_TIER_KEY_PREFIX}/{name}/"
                )
            else:
                # The own-region general-purpose bucket is not resolvable yet.
                # Drop the cold tier but keep the hot-path store operating.
                result.cold_tier_unresolved = True
                result.error = (
                    "general-purpose regional bucket for region "
                    f"{self.region} could not be resolved; cold tier disabled, "
                    "hot-path store still active"
                )

        return result

    def _metadata_server_url(self, master_address: str) -> str:
        """Return the metadata server URL, deriving it from the master host.

        Regional configuration may supply the metadata server URL directly.
        When it does not, the URL defaults to the master host on the metadata
        port; if no master host is known the conventional in-cluster service
        name is used.
        """
        configured = os.environ.get(MOONCAKE_METADATA_SERVER_ENV, "").strip()
        if configured:
            return configured
        host = master_address.rsplit(":", 1)[0] if master_address else MOONCAKE_MASTER_SERVICE
        return f"http://{host}:{MOONCAKE_METADATA_PORT}/metadata"

    def _resolve_regional_shared_bucket(self) -> str | None:
        """Resolve the own-region general-purpose bucket name, or ``None``.

        Reads the monitor's own region's ``/name`` discovery value for the
        always-on general-purpose regional bucket. Returns ``None`` when the
        value is absent (the region's stack is not yet deployed) or cannot be
        read, so the caller can drop the cold tier without disturbing the
        hot-path store. The read runs inside a reconcile pass, so its client
        gets :func:`gco.aws_client_config.in_cluster_lookup_config`.
        """
        from gco.aws_client_config import in_cluster_lookup_config
        from gco.services.aws_ssm import get_ssm_parameter_optional

        param_name = f"{_regional_shared_ssm_parameter_prefix()}/name"
        try:
            bucket = get_ssm_parameter_optional(
                param_name, region=self.region, config=in_cluster_lookup_config()
            )
            return bucket if isinstance(bucket, str) and bucket else None
        except Exception as e:  # any read failure means "unresolved"
            logger.warning(
                "Failed to resolve general-purpose regional bucket for %s: %s",
                self.region,
                e,
            )
            return None

    # ------------------------------------------------------------------
    # Regional scope boundary (intra-region RDMA enforcement)
    # ------------------------------------------------------------------

    def _region_of_address(self, address: str) -> str:
        """Return the address's explicit AWS region or safe local classification.

        Bare Service names and Kubernetes ``.svc`` names are local by
        construction, whatever words the endpoint or namespace name contains
        (``my-llama-3-prefill.gco-inference.svc.cluster.local`` is this
        cluster's). For any other host an embedded AWS region token is
        authoritative; a host without one is external and ambiguous, so it is
        classified as ``"unknown"`` and rejected by regional-scope checks.
        """
        candidate = (address or "").strip()
        if not candidate:
            return "unknown"

        try:
            parsed = urlsplit(candidate if "://" in candidate else f"//{candidate}")
            host = (parsed.hostname or "").rstrip(".").lower()
        except ValueError:
            return "unknown"
        if not host:
            return "unknown"

        if "." not in host or host.endswith((".svc", ".svc.cluster.local")):
            return self.region
        match = _REGION_TOKEN_PATTERN.search(host)
        if match:
            return match.group(0)
        return "unknown"

    def _resolve_regional_scope(
        self,
        name: str,
        ns: str,
        spec: dict[str, Any],
        region_services: dict[str, Any] | None,
    ) -> RegionalScopeResolution:
        """Confirm a disaggregated topology wires only to its own region.

        Gathers every address the own-region topology connects to — the
        ``MooncakeConnector`` peers (the sibling role Services for prefill and
        decode), the shared master's RPC address, and the metadata server — and
        confirms each resolves to the monitor's own region. Any explicitly
        supplied peer addresses in the spec are checked too, so a misconfigured
        endpoint that points a peer or master at another region is caught
        before any role pod is materialized.

        An endpoint that enumerates two or more target regions runs one
        independent topology per region: each region's monitor reconciles only
        its own topology (it reconciles only while ``self.region`` is one of the
        target regions), and this resolution confirms that topology's addresses
        never cross into another region.

        Args:
            name: The endpoint name; used to derive the in-cluster peer Service
                names for the disaggregated roles.
            ns: The namespace the topology materializes into.
            spec: The endpoint spec being reconciled.
            region_services: The resolved in-region addresses (from
                :meth:`_resolve_region_services`), or ``None`` when none were
                resolved. Supplies the master and metadata addresses to check.

        Returns:
            A :class:`RegionalScopeResolution`. When every resolved address is
            own-region, ``in_region`` is ``True`` and the caller may materialize
            the role Deployments. When any address resolves to another region,
            ``in_region`` is ``False``, ``state`` is ``"failed"``, and ``error``
            names the offending addresses; the caller then materializes no role
            Deployments and leaves any prior resources unchanged.
        """
        mooncake = spec.get("mooncake") or {}
        mode = mooncake.get("mode")
        roles = _WORKER_ROLES_BY_MODE.get(mode, set()) if isinstance(mode, str) else set()

        # MooncakeConnector peers are the sibling role Services within this
        # namespace; collect them in a stable order for deterministic reporting.
        addresses: list[str] = []
        if "prefill" in roles or "decode" in roles:
            for role in ("prefill", "decode"):
                addresses.append(f"{name}-{role}.{ns}.svc.cluster.local")

        # The shared master and metadata server the pods reach. These come from
        # the own-region resolution, but are checked here so a foreign address
        # supplied through regional configuration is still caught.
        if region_services:
            master = region_services.get("master_server_address")
            metadata = region_services.get("metadata_server")
            if master:
                addresses.append(str(master))
            if metadata:
                addresses.append(str(metadata))

        # Defensive: honor any explicit peer/master addresses authored on the
        # spec so a hand-edited endpoint cannot smuggle in an out-of-region peer.
        store = mooncake.get("store") or {}
        transfer = mooncake.get("transfer") or {}
        for candidate in (
            store.get("master_server_address"),
            store.get("metadata_server"),
        ):
            if candidate:
                addresses.append(str(candidate))
        explicit_peers = transfer.get("peer_addresses")
        if isinstance(explicit_peers, list):
            addresses.extend(str(peer) for peer in explicit_peers if peer)

        # De-duplicate while preserving first-seen order.
        seen: set[str] = set()
        ordered: list[str] = []
        for address in addresses:
            if address not in seen:
                seen.add(address)
                ordered.append(address)

        resolved_regions = [(address, self._region_of_address(address)) for address in ordered]
        out_of_region = [
            (address, region) for address, region in resolved_regions if region != self.region
        ]

        if out_of_region:
            detail = ", ".join(
                f"{address!r} resolves to region {region}" for address, region in out_of_region
            )
            logger.error(
                "Cross-region boundary violation for endpoint %s in %s: %s",
                name,
                self.region,
                detail,
            )
            return RegionalScopeResolution(
                in_region=False,
                peer_addresses=ordered,
                state="failed",
                error=(f"cross-region boundary violation: {detail}; expected region {self.region}"),
            )

        return RegionalScopeResolution(in_region=True, peer_addresses=ordered)
