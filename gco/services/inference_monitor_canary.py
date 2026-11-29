"""Canary Deployments of classic endpoints.

A ``canary`` block on a classic endpoint runs a second Deployment and Service,
``{name}-canary``, on another image. The Region status reports the canary's
readiness, and the authenticated inference proxy sends a share of the traffic
to it only once this Region reports it fully Ready on that image. Without the
block, the canary's objects are deleted.
"""

from typing import Any

from kubernetes.client.exceptions import ApiException

from gco.k8s_objects import present
from gco.services.inference_monitor_base import ForeignEndpointResourceError, logger
from gco.services.inference_monitor_deployments import DeploymentMixin, _rolled_out_ready_replicas
from gco.services.inference_monitor_services import ServiceMixin
from gco.services.inference_monitor_tls import EndpointTLSMixin, _tls_proxy_config_map_name


class CanaryMixin(EndpointTLSMixin, ServiceMixin, DeploymentMixin):
    """Creates, converges and removes an endpoint's canary."""

    def _reconcile_canary(
        self,
        name: str,
        namespace: str,
        spec: dict[str, Any],
        canary: dict[str, Any],
        endpoint: dict[str, Any],
    ) -> dict[str, Any]:
        """Reconcile a classic canary and return observed readiness for routing."""
        canary_image_value = canary.get("image")
        if not isinstance(canary_image_value, str) or not canary_image_value.strip():
            raise ValueError("canary.image must be a non-empty string")
        canary_image = canary_image_value.strip()

        canary_replicas = canary.get("replicas", 1)
        if (
            not isinstance(canary_replicas, int)
            or isinstance(canary_replicas, bool)
            or canary_replicas < 1
        ):
            raise ValueError("canary.replicas must be a positive integer")

        canary_weight = canary.get("weight", 10)
        if (
            not isinstance(canary_weight, int)
            or isinstance(canary_weight, bool)
            or not 1 <= canary_weight <= 99
        ):
            raise ValueError("canary.weight must be an integer between 1 and 99")

        canary_name = f"{name}-canary"
        del endpoint  # Per-endpoint routing metadata is legacy and intentionally ignored.

        canary_spec = dict(spec)
        canary_spec["image"] = canary_image
        canary_spec["replicas"] = canary_replicas
        canary_spec.pop("canary", None)
        # A canary image is explicit and global. Retaining the primary's
        # region_image_uris would silently deploy the old regional image.
        canary_spec.pop("region_image_uris", None)

        deployment = self._get_deployment(canary_name, namespace)
        state = "creating"
        ready_replicas = 0
        # The canary runs its endpoint's TLS sidecar program; it has no
        # ConfigMap of its own to create or clean up.
        tls_proxy_config_map = _tls_proxy_config_map_name(name)
        if deployment is None:
            logger.info("Creating canary deployment %s with image %s", canary_name, canary_image)
            self._create_deployment(
                canary_name,
                namespace,
                canary_spec,
                tls_proxy_config_map=tls_proxy_config_map,
            )
            self._create_service(canary_name, namespace, canary_spec)
        else:
            self._ensure_service(canary_name, namespace, canary_spec)
            self._converge_endpoint_tls_proxy(
                canary_name,
                namespace,
                deployment,
                config_map_name=tls_proxy_config_map,
                fallback_port=canary_spec.get("port", 8000),
            )
            current_image = self._get_deployment_image(deployment)
            # A stopped endpoint's canary sits at 0 replicas; only an unset
            # count means Kubernetes' default of 1.
            live_replicas = deployment.spec.replicas
            current_replicas = 1 if live_replicas is None else live_replicas
            # Routing trusts this count to mean "Ready on canary_image": pods of
            # an earlier canary template do not count.
            present(deployment.status, "deployment.status")
            ready_replicas = _rolled_out_ready_replicas(deployment)
            if current_image != canary_image:
                self._update_deployment_image(canary_name, namespace, canary_image)
                ready_replicas = 0
                state = "updating"
            elif current_replicas != canary_replicas:
                self._scale_deployment(canary_name, namespace, canary_replicas)
                ready_replicas = min(ready_replicas, canary_replicas)
                state = "updating"
            elif ready_replicas >= canary_replicas:
                state = "running"

        # Canary selection happens behind ``gco-system/inference-proxy``; the
        # shared ``gco-system/gco-gateway`` HTTPRoute is never changed per
        # endpoint. The shared inference proxy consumes the observed canary
        # status returned here.
        return {
            "state": state,
            "image": canary_image,
            "weight": canary_weight,
            "replicas_ready": ready_replicas,
            "replicas_desired": canary_replicas,
        }

    def _cleanup_canary(self, name: str, namespace: str) -> None:
        """Remove only canary objects carrying this reconciliation authority.

        An object at the canary's name that belongs to another endpoint (one
        named ``{name}-canary``, say) is not this endpoint's canary and is left
        alone.
        """
        canary_name = f"{name}-canary"
        deployment = self._get_owned_deployment(canary_name, namespace)
        if deployment is not None:
            self._assert_mutation_authority()
            try:
                self.apps_v1.delete_namespaced_deployment(
                    canary_name,
                    namespace,
                    body=self._delete_options_for(
                        deployment, kind="deployment", resource_name=canary_name
                    ),
                    _request_timeout=self._k8s_timeout,
                )
                logger.info("Deleted canary deployment %s", canary_name)
            except ApiException as error:
                if error.status != 404:
                    logger.error("Failed to delete canary deployment %s: %s", canary_name, error)
        try:
            service = self._authorize_existing_service(canary_name, namespace)
        except ForeignEndpointResourceError:
            pass
        except ApiException as error:
            if error.status != 404:
                logger.error("Failed to read canary service %s: %s", canary_name, error)
        else:
            self._assert_mutation_authority()
            try:
                self.core_v1.delete_namespaced_service(
                    canary_name,
                    namespace,
                    body=self._delete_options_for(
                        service, kind="service", resource_name=canary_name
                    ),
                    _request_timeout=self._k8s_timeout,
                )
                logger.info("Deleted canary service %s", canary_name)
            except ApiException as error:
                if error.status != 404:
                    logger.error("Failed to delete canary service %s: %s", canary_name, error)
