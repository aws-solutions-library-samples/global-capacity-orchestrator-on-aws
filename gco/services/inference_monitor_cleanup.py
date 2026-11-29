"""Deleting the Kubernetes objects of an endpoint.

Runs when an endpoint is deleted or leaves this Region. The names of every
object an endpoint can own derive from its name, so cleanup deletes each one by
name under the ownership checks, including the generated admin Secret and the
per-endpoint Ingresses releases up to v4.1.0 created. An object counts as gone
only once a read finds it absent, and objects its controllers generated
(ReplicaSets, Pods, Endpoints, EndpointSlices) are read too, so the Region
acknowledges cleanup only when nothing is left.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from kubernetes.client.exceptions import ApiException

from gco.services.inference_monitor_authority import _legacy_ingress_names
from gco.services.inference_monitor_autoscaling import AutoscalingMixin
from gco.services.inference_monitor_base import ResourceCleanupResult
from gco.services.inference_monitor_pd_proxy import AdminApiKeySecretError, PdProxyMixin
from gco.services.inference_monitor_tls import _tls_proxy_config_map_name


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


class CleanupMixin(PdProxyMixin, AutoscalingMixin):
    """Deletes every object an endpoint owns and reports what is still present."""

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
