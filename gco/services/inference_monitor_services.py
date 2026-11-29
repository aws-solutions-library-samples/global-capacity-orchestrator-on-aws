"""The ClusterIP Services in front of model pods.

Every Service selects ``gco.io/type: inference`` next to its ``app`` label and
publishes only the pods' TLS sidecar port, 8443. An existing Service that
publishes anything else is patched to that one port.
"""

from functools import partial
from typing import Any

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from gco.services.inference_monitor_authority import ResourceAuthorityMixin
from gco.services.inference_monitor_base import logger
from gco.services.inference_monitor_tls import (
    ENDPOINT_TLS_PORT,
    _endpoint_service_ports,
    _service_publishes_only_tls,
)

# Label selector identifying inference workload pods (prefill/decode/proxy and
# legacy single-Deployment endpoints). Used as both the target and the peer of
# the intra-namespace allow rules.
INFERENCE_POD_SELECTOR = {"gco.io/type": "inference"}


def _inference_service_selector(app: str, **extra: str) -> dict[str, str]:
    """The ``spec.selector`` of every ClusterIP Service fronting inference pods.

    The selector carries ``gco.io/type: inference`` next to the per-endpoint
    ``app`` label, and that is load-bearing under enforced NetworkPolicies on
    the VPC CNI: its egress probe sees ClusterIP traffic before kube-proxy's
    DNAT, so the network policy controller admits a Service's ClusterIP only
    when the Service's own selector matches the policy peer's ``podSelector``
    (``gco.io/type: inference`` in ``allow-inference-proxy-to-inference`` and
    ``allow-inference-internal``). With ``app`` alone the pods were admitted
    and the Service in front of them was not, and the inference proxy's
    requests timed out against a healthy endpoint.
    """
    return {"app": app, **INFERENCE_POD_SELECTOR, **extra}


class ServiceMixin(ResourceAuthorityMixin):
    """Creates the ClusterIP Services of an endpoint and converges their ports."""

    def _authorize_existing_service(
        self, name: str, namespace: str, service: Any | None = None
    ) -> Any:
        """Authorize the live Service ``name``, read here unless ``service`` is given."""
        if service is None:
            service = self.core_v1.read_namespaced_service(
                name, namespace, _request_timeout=self._k8s_timeout
            )
        return self._authorize_resource(
            service,
            kind="service",
            resource_name=name,
            patch_metadata=partial(
                self.core_v1.patch_namespaced_service,
                name,
                namespace,
                _request_timeout=self._k8s_timeout,
            ),
            read_resource=lambda: self.core_v1.read_namespaced_service(
                name, namespace, _request_timeout=self._k8s_timeout
            ),
            delete_resource=partial(
                self.core_v1.delete_namespaced_service,
                name,
                namespace,
                _request_timeout=self._k8s_timeout,
            ),
        )

    def _converge_service_ports(self, name: str, namespace: str, service: Any) -> bool:
        """Move an authorized Service that predates the TLS sidecar onto it.

        A Service created before the sidecar existed publishes plain HTTP (port
        80 or 8000 straight to the model). It is patched in place, so its
        ClusterIP and DNS name never change, to publish only the sidecar port.
        A JSON merge patch replaces the whole ``ports`` list: a strategic merge
        keys ports by number and would keep the old unnamed port beside the new
        one, which the API rejects (a multi-port Service must name every port).
        The observed resourceVersion makes the patch a compare-and-swap.

        Returns:
            ``True`` when the Service was patched.
        """
        if _service_publishes_only_tls(service):
            return False
        _metadata, _annotations, _uid, resource_version = self._object_metadata(service)
        body: dict[str, Any] = {"spec": {"ports": _endpoint_service_ports()}}
        if resource_version:
            body["metadata"] = {"resourceVersion": resource_version}
        self._assert_mutation_authority()
        self.core_v1.patch_namespaced_service(
            name,
            namespace,
            body=body,
            _content_type="application/merge-patch+json",
            _request_timeout=self._k8s_timeout,
        )
        logger.info(
            "Moved service %s/%s to the TLS sidecar port %d", namespace, name, ENDPOINT_TLS_PORT
        )
        return True

    def _create_role_service(self, name: str, ns: str, role: str, port: int = 8000) -> None:
        """Create the ClusterIP Service that fronts one role's pods.

        Named ``{name}-{role}`` and selecting that role Deployment's app label,
        so the PD proxy can address prefill or decode by stable in-cluster DNS.
        Routing through a Service means kube-proxy load-balances across only the
        role's Ready pods, which is what gives the proxy ready-only decode
        routing without watching the Kubernetes API. Idempotent at the API
        boundary: an already-present Service is kept and moved onto the TLS
        port if it predates it.

        The Service publishes only the role pods' TLS sidecar port. ``port`` is
        the role pods' model-server port, which the Service deliberately no
        longer exposes (the sidecar forwards to it over pod loopback); it is
        accepted and ignored so existing callers keep their signature.
        """
        del port
        deploy_name = f"{name}-{role}"
        service = client.V1Service(
            metadata=client.V1ObjectMeta(
                name=deploy_name,
                namespace=ns,
                labels=self._owned_labels(
                    {
                        "app": deploy_name,
                        "project": "gco",
                        "gco.io/type": "inference",
                        "gco.io/role": role,
                    }
                ),
                annotations=self._provenance_annotations(),
            ),
            spec=client.V1ServiceSpec(
                selector=_inference_service_selector(deploy_name),
                ports=_endpoint_service_ports(),
                type="ClusterIP",
            ),
        )
        read_service = partial(
            self.core_v1.read_namespaced_service,
            deploy_name,
            ns,
            _request_timeout=self._k8s_timeout,
        )

        def create() -> None:
            self.core_v1.create_namespaced_service(ns, service, _request_timeout=self._k8s_timeout)
            self._confirm_created_resource(
                kind="service",
                resource_name=deploy_name,
                read_resource=read_service,
                delete_resource=partial(
                    self.core_v1.delete_namespaced_service,
                    deploy_name,
                    ns,
                    _request_timeout=self._k8s_timeout,
                ),
            )

        existing = self._read_or_create(read_service, create)
        if existing is None:
            logger.info("Created role service %s/%s", ns, deploy_name)
            return
        existing = self._authorize_existing_service(deploy_name, ns, existing)
        self._converge_service_ports(deploy_name, ns, existing)
        logger.info("Role service %s/%s already exists", ns, deploy_name)

    def _create_service(self, name: str, namespace: str, spec: dict[str, Any]) -> None:
        """Create the internal ClusterIP Service for an inference endpoint.

        The Service publishes only the pods' TLS sidecar port, whatever port
        the model serves on, so ``spec`` no longer shapes it; the parameter is
        kept so every caller shares one signature with :meth:`_ensure_service`.
        """
        del spec

        service = client.V1Service(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=namespace,
                labels=self._owned_labels(
                    {
                        "app": name,
                        "project": "gco",
                        "gco.io/type": "inference",
                    }
                ),
                annotations=self._provenance_annotations(),
            ),
            spec=client.V1ServiceSpec(
                selector=_inference_service_selector(name),
                ports=_endpoint_service_ports(),
                type="ClusterIP",
            ),
        )

        self._assert_mutation_authority()
        try:
            self.core_v1.create_namespaced_service(
                namespace, service, _request_timeout=self._k8s_timeout
            )
            self._confirm_created_resource(
                kind="service",
                resource_name=name,
                read_resource=partial(
                    self.core_v1.read_namespaced_service,
                    name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
                delete_resource=partial(
                    self.core_v1.delete_namespaced_service,
                    name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            )
            logger.info("Created service %s/%s", namespace, name)
        except ApiException as error:
            if error.status != 409:
                raise
            existing = self._authorize_existing_service(name, namespace)
            self._converge_service_ports(name, namespace, existing)
            logger.info("Service %s/%s already exists", namespace, name)

    def _ensure_service(self, name: str, namespace: str, spec: dict[str, Any]) -> None:
        """Ensure an owned endpoint Service exists on the TLS port.

        An absent Service is recreated; one that predates the TLS sidecar is
        moved onto it in place.
        """
        try:
            existing = self._authorize_existing_service(name, namespace)
        except ApiException as error:
            if error.status == 404:
                logger.warning("Service %s/%s missing, recreating", namespace, name)
                self._create_service(name, namespace, spec)
                return
            raise
        self._converge_service_ports(name, namespace, existing)
