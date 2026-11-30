"""The prefill-decode proxy in front of a split Mooncake endpoint.

Requests reach a ``disaggregated`` or ``both`` endpoint only through its
``{name}-proxy`` Deployment. The proxy runs ``mooncake_pd_proxy.py`` from the
``{name}-pd-proxy`` ConfigMap, listens on pod loopback behind its own TLS
sidecar, and routes to the prefill and decode Services over HTTPS verified
against the internal CA. Its admin API key comes from a Secret the endpoint
names, or from a ``{name}-admin`` Secret the monitor generates and owns.
"""

import base64
import secrets
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Any

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from gco.k8s_objects import present
from gco.services.inference_monitor_base import _LIFECYCLE_ANNOTATION, ReconcileFencedError, logger
from gco.services.inference_monitor_deployments import DeploymentMixin, _pod_template_annotations
from gco.services.inference_monitor_mooncake_config import (
    MOONCAKE_MASTER_RPC_PORT,
    MOONCAKE_MASTER_SERVICE,
)
from gco.services.inference_monitor_services import ServiceMixin, _inference_service_selector
from gco.services.inference_monitor_tls import (
    ENDPOINT_TLS_PORT,
    ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION,
    ENDPOINT_TLS_SECRET,
    MODEL_POD_TERMINATION_GRACE_SECONDS,
    _endpoint_service_ports,
    _endpoint_tls_pod_annotations,
    _tls_proxy_config_map_name,
    build_endpoint_tls_proxy,
)


class AdminApiKeySecretError(Exception):
    """A user-named proxy admin API key Secret is missing or empty.

    Raised before the prefill-decode proxy is materialized when a Secret named
    by ``proxy.admin_api_key_secret`` is absent or carries no usable
    ``ADMIN_API_KEY`` value. An endpoint that names no Secret takes the separate
    auto-managed path and receives a generated ``{name}-admin`` Secret. The
    proxy never starts without a usable key, so no proxy Deployment or Service
    is created on this error. ``secret`` records the rejected Secret name.
    """

    def __init__(self, secret: str | None, reason: str):
        self.secret = secret
        self.reason = reason
        named = repr(secret) if secret else "<unnamed>"
        super().__init__(f"Admin API key Secret {named} is unusable: {reason}")


# --- PD proxy behavior -------------------------------------------------------
#
# When the prefill-decode proxy that fronts a disaggregated endpoint cannot hand
# a request to a decode pod, it refuses the request instead of streaming a
# partial generation. The refusal carries a stable status and message so
# clients can distinguish "no backend yet" from a model error. These are the
# settings the proxy program (gco/services/mooncake_pd_proxy.py) reads besides
# its listen address, role Service URLs, CA bundle and admin key;
# ``build_pd_proxy_config`` renders them.
PD_PROXY_NO_DECODE_BACKEND_STATUS = "503"
PD_PROXY_NO_DECODE_BACKEND_MESSAGE = "no available decode backend"
PD_PROXY_NO_DECODE_BACKEND_STATUS_ENV = "PD_PROXY_NO_DECODE_BACKEND_STATUS"
PD_PROXY_NO_DECODE_BACKEND_MESSAGE_ENV = "PD_PROXY_NO_DECODE_BACKEND_MESSAGE"

# The first setting releases up to v8.23.0 gave every PD proxy, and one the
# program never acted on. A live proxy that carries it keeps that release's
# environment (see ``build_pd_proxy_config``).
PD_PROXY_RELEASED_ENV_MARKER = "PD_PROXY_RESIDENCY_TIMEOUT_SECONDS"

# Marker label carried by proxy pods so a Service can select the proxy alone,
# distinct from the prefill/decode role pods (which carry their own role marker).
PD_PROXY_ROLE_LABEL = "proxy"

# Name of the container that runs the proxy program in each proxy pod.
PD_PROXY_CONTAINER = "proxy"

# TCP port the proxy container listens on for authenticated serving requests.
PD_PROXY_PORT = 8000

# Environment variable the proxy reads its admin key from, and the data key the
# backing Kubernetes Secret stores it under. The key value is delivered to the
# container through a Secret reference at pod start — it is never written to the
# endpoint spec or passed as a command-line argument.
PD_PROXY_ADMIN_API_KEY_ENV = "ADMIN_API_KEY"
ADMIN_API_KEY_SECRET_DATA_KEY = "ADMIN_API_KEY"  # nosec B105  # Secret data key name, not the key value

# The proxy program (gco/services/mooncake_pd_proxy.py) is shipped to the proxy
# pod as a ConfigMap and run from this mount path. The prefill/decode backend
# URLs and the listen port are passed to it through these env vars; it routes to
# the role pods through their in-cluster Services so kube-proxy load-balances
# across only the Ready endpoints of each role.
PD_PROXY_SCRIPT_FILENAME = "mooncake_pd_proxy.py"
PD_PROXY_CONFIG_MOUNT_DIR = "/etc/pd-proxy"
PD_PROXY_SCRIPT_PATH = f"{PD_PROXY_CONFIG_MOUNT_DIR}/{PD_PROXY_SCRIPT_FILENAME}"
PD_PROXY_PORT_ENV = "PD_PROXY_PORT"
PD_PROXY_PREFILL_URL_ENV = "PD_PROXY_PREFILL_URL"
PD_PROXY_DECODE_URL_ENV = "PD_PROXY_DECODE_URL"

# The router binds pod loopback, so the only way into it from the pod network
# is the pod's own TLS sidecar: nothing else in the namespace can reach it in
# plaintext, and it needs no NetworkPolicy of its own to stay that way.
PD_PROXY_HOST_ENV = "PD_PROXY_HOST"
PD_PROXY_BIND_HOST = "127.0.0.1"

# The router verifies the prefill and decode Services against the GCO internal
# CA alone. cert-manager writes the issuing CA into every leaf Secret it signs,
# so the CA certificate is projected, on its own, from the endpoint wildcard
# Secret into a separate read-only volume: the router container never mounts a
# private key. The path matches ``internal_tls.DEFAULT_INTERNAL_CA_FILE``, the
# convention every GCO in-cluster client follows.
PD_PROXY_CA_FILE_ENV = "PD_PROXY_CA_FILE"
INTERNAL_CA_VOLUME = "internal-ca"
INTERNAL_CA_KEY = "ca.crt"
INTERNAL_CA_MOUNT_DIR = "/var/run/gco/ca"
PD_PROXY_CA_FILE = f"{INTERNAL_CA_MOUNT_DIR}/{INTERNAL_CA_KEY}"


def build_pd_proxy_config(
    mooncake: Mapping[str, Any], *, released_layout: bool = False
) -> dict[str, str]:
    """Return the settings the prefill-decode proxy runs with.

    A proxy gets the settings its program (``gco/services/mooncake_pd_proxy.py``)
    reads: the stable status and message it answers with, instead of streaming
    any partial output, when it cannot reach a decode backend. The rest of its
    environment (listen address, role Service URLs, CA bundle, admin key) is
    added by :meth:`InferenceMonitor._create_pd_proxy`.

    Releases up to v8.23.0 also rendered seven settings the program never acted
    on: a bounded, non-blocking store residency lookup it never made (three
    settings), Ready-only decode routing, a reject action for an unreachable
    decode backend, a same-role scheduling strategy, and the store address. The
    role Services already route only to Ready pods and kube-proxy spreads
    requests across them. With ``released_layout`` the result is that
    environment exactly: names, values and order. A proxy those releases
    created keeps it, because dropping a variable changes the pod template, and
    the Deployment would then restart every proxy pod and cut the streams they
    serve.

    Args:
        mooncake: The ``spec["mooncake"]`` block; the released layout reads the
            scheduling strategy of its optional ``proxy`` section.
        released_layout: Render the environment of releases up to v8.23.0.

    Returns:
        A mapping of environment variable name to value, ready to attach to the
        proxy container.
    """
    if not released_layout:
        return {
            PD_PROXY_NO_DECODE_BACKEND_STATUS_ENV: PD_PROXY_NO_DECODE_BACKEND_STATUS,
            PD_PROXY_NO_DECODE_BACKEND_MESSAGE_ENV: PD_PROXY_NO_DECODE_BACKEND_MESSAGE,
        }
    proxy = mooncake.get("proxy", {}) or {}
    return {
        PD_PROXY_RELEASED_ENV_MARKER: "2",
        "PD_PROXY_RESIDENCY_CHECK_BLOCKING": "false",
        "PD_PROXY_RESIDENCY_MISS_TARGET": "prefill",
        "PD_PROXY_DECODE_ROUTING": "ready_only",
        "PD_PROXY_NO_DECODE_BACKEND_ACTION": "reject",
        PD_PROXY_NO_DECODE_BACKEND_STATUS_ENV: PD_PROXY_NO_DECODE_BACKEND_STATUS,
        PD_PROXY_NO_DECODE_BACKEND_MESSAGE_ENV: PD_PROXY_NO_DECODE_BACKEND_MESSAGE,
        "PD_PROXY_SCHEDULING": proxy.get("scheduling") or "round_robin",
        "PD_PROXY_STORE_ADDRESS": f"{MOONCAKE_MASTER_SERVICE}:{MOONCAKE_MASTER_RPC_PORT}",
    }


def _carries_released_pd_proxy_env(deployment: Any) -> bool:
    """Whether a live PD proxy Deployment still has the environment of v8.23.0 or earlier."""
    template = getattr(getattr(deployment, "spec", None), "template", None)
    containers = getattr(getattr(template, "spec", None), "containers", None) or []
    return any(
        getattr(variable, "name", None) == PD_PROXY_RELEASED_ENV_MARKER
        for container in containers
        if getattr(container, "name", None) == PD_PROXY_CONTAINER
        for variable in getattr(container, "env", None) or []
    )


def _pd_proxy_replicas(mooncake: Mapping[str, Any]) -> int:
    """The prefill-decode proxy's replica count: ``mooncake.proxy.replicas``, at least one."""
    proxy = mooncake.get("proxy")
    replicas = proxy.get("replicas", 1) if isinstance(proxy, dict) else 1
    if not isinstance(replicas, int) or isinstance(replicas, bool) or replicas < 1:
        return 1
    return replicas


def _role_service_url(name: str, ns: str, role: str) -> str:
    """Return the verified-HTTPS URL the PD proxy uses for one role Service.

    The fully qualified Service name is what the ``gco-inference`` wildcard
    certificate covers, so hostname verification in the router succeeds
    against exactly the name it dials.
    """
    return f"https://{name}-{role}.{ns}.svc.cluster.local:{ENDPOINT_TLS_PORT}"


def _pd_proxy_health_probe(*, liveness: bool) -> client.V1Probe:
    """Exec probe for the PD router, which listens on pod loopback only.

    The kubelet dials probes at the pod IP, so neither an httpGet nor a
    tcpSocket check can reach a loopback listener. An exec probe checks the
    router process itself; probing through the TLS sidecar instead would let
    a sidecar fault restart a healthy router (the sidecar has its own probes).
    It follows the repo's lean exec-probe shape: an isolated interpreter
    without ``site`` and a bare-socket request instead of ``urllib``, with
    every socket wait bounded below the probe timeout. The router image ships
    ``python3`` (not ``python``), the same interpreter the pod already runs.
    """
    command = [
        "python3",
        "-I",
        "-S",
        "-c",
        "import socket,sys;"
        f"s=socket.create_connection(('127.0.0.1',{PD_PROXY_PORT}),3);"
        "s.settimeout(3);"
        "s.sendall(b'GET /healthz HTTP/1.0\\r\\n\\r\\n');"
        "sys.exit(0 if s.makefile('rb').readline().split(b' ')[1:2]==[b'200'] else 1)",
    ]
    if liveness:
        return client.V1Probe(
            _exec=client.V1ExecAction(command=command),
            initial_delay_seconds=30,
            period_seconds=15,
            timeout_seconds=10,
            failure_threshold=5,
        )
    return client.V1Probe(
        _exec=client.V1ExecAction(command=command),
        initial_delay_seconds=10,
        period_seconds=10,
        timeout_seconds=5,
        failure_threshold=3,
    )


class PdProxyMixin(ServiceMixin, DeploymentMixin):
    """Materializes the PD proxy, its ConfigMap and Service, and its admin API key Secret."""

    def _verify_admin_api_key_secret(self, proxy: dict[str, Any], ns: str) -> str:
        """Confirm the proxy admin key Secret exists and carries a key value.

        The proxy guards a privileged admin path and must never run without a
        usable ``ADMIN_API_KEY``. This reads the Secret named by
        ``proxy.admin_api_key_secret`` and confirms it holds a non-empty
        ``ADMIN_API_KEY`` value, so the value itself never has to be carried on
        the spec or a command argument.

        Args:
            proxy: The ``spec["mooncake"]["proxy"]`` block; ``admin_api_key_secret``
                names the backing Secret.
            ns: The namespace the Secret lives in.

        Returns:
            The verified Secret name, suitable for a Secret reference.

        Raises:
            AdminApiKeySecretError: If the spec names no Secret, the Secret is
                absent, or its ``ADMIN_API_KEY`` value is empty or missing.
        """
        secret_name = proxy.get("admin_api_key_secret")
        if not isinstance(secret_name, str) or not secret_name:
            raise AdminApiKeySecretError(None, "no admin API key Secret was named")

        try:
            secret = self.core_v1.read_namespaced_secret(
                secret_name, ns, _request_timeout=self._k8s_timeout
            )
        except ApiException as e:
            if e.status == 404:
                raise AdminApiKeySecretError(secret_name, "Secret not found") from e
            raise

        if not self._secret_has_admin_api_key(secret):
            raise AdminApiKeySecretError(
                secret_name,
                f"{ADMIN_API_KEY_SECRET_DATA_KEY} value is empty or missing",
            )

        return secret_name

    @staticmethod
    def _secret_has_admin_api_key(secret: client.V1Secret) -> bool:
        """Return whether ``secret`` carries a non-empty ``ADMIN_API_KEY``.

        Both the base64 ``data`` and the plaintext ``string_data`` views are
        considered, and a value is treated as present only when it decodes to a
        non-empty string.
        """
        string_data = secret.string_data or {}
        plain = string_data.get(ADMIN_API_KEY_SECRET_DATA_KEY)
        if plain:
            return True

        data = secret.data or {}
        encoded = data.get(ADMIN_API_KEY_SECRET_DATA_KEY)
        if not encoded:
            return False
        try:
            return bool(base64.b64decode(encoded))
        except ValueError, TypeError:
            # A value that cannot be decoded is unusable as an admin key.
            return False

    def _ensure_admin_api_key_secret(
        self,
        name: str,
        proxy: dict[str, Any],
        ns: str,
        lifecycle_id: str,
    ) -> str:
        """Return the proxy admin-key Secret name, provisioning one if needed.

        The prefill-decode proxy guards a privileged admin path and must never
        run without a usable ``ADMIN_API_KEY``. Two paths satisfy that:

        - **Bring-your-own**: when the proxy block names a Secret, that Secret
          must already exist and carry a non-empty ``ADMIN_API_KEY``; otherwise
          the deployment is rejected, so a typo or a missing pre-created Secret
          fails fast. The named Secret is only read, never created or mutated.
        - **Auto-managed**: when the proxy names no Secret, a per-endpoint
          ``{name}-admin`` Secret is provisioned create-if-absent with a
          generated key, so a split deploy needs no manual Secret. The generated
          key only ever lives in the cluster — it is never written to the
          endpoint spec, a command argument, or a log line.

        Args:
            name: The endpoint name, used to derive the auto-managed Secret name.
            proxy: The ``spec["mooncake"]["proxy"]`` block.
            ns: The namespace the Secret lives in.

        Returns:
            The Secret name to reference from the proxy container.

        Raises:
            AdminApiKeySecretError: Only on the bring-your-own path, when the
                named Secret is absent or its ``ADMIN_API_KEY`` is empty. The
                auto-managed path never raises this.
        """
        named = proxy.get("admin_api_key_secret")
        if isinstance(named, str) and named:
            return self._verify_admin_api_key_secret(proxy, ns)
        return self._provision_admin_api_key_secret(f"{name}-admin", ns, lifecycle_id)

    def _provision_admin_api_key_secret(
        self,
        secret_name: str,
        ns: str,
        lifecycle_id: str,
    ) -> str:
        """Create the auto-managed proxy admin-key Secret if absent.

        Uses create-if-absent semantics so the key stays stable across reconcile
        passes: an existing Secret (the steady state, or one a prior pass
        created) is left untouched, and a concurrent create (409) is treated as
        success. A freshly created Secret carries a cryptographically strong
        64-character hex ``ADMIN_API_KEY`` from :func:`secrets.token_hex`, which
        reaches the proxy only through a Secret reference — the value is never
        logged or written to the spec.

        Args:
            secret_name: The Secret to ensure exists (``{endpoint}-admin``).
            ns: The namespace to create it in.

        Returns:
            The Secret name, ready for a Secret reference.
        """
        try:
            existing = self.core_v1.read_namespaced_secret(
                secret_name,
                ns,
                _request_timeout=self._k8s_timeout,
            )
        except ApiException as e:
            if e.status != 404:
                raise
        else:
            existing = self._authorize_resource(
                existing,
                kind="secret",
                resource_name=secret_name,
                patch_metadata=partial(
                    self.core_v1.patch_namespaced_secret,
                    secret_name,
                    ns,
                    _request_timeout=self._k8s_timeout,
                ),
                read_resource=lambda: self.core_v1.read_namespaced_secret(
                    secret_name, ns, _request_timeout=self._k8s_timeout
                ),
                delete_resource=partial(
                    self.core_v1.delete_namespaced_secret,
                    secret_name,
                    ns,
                    _request_timeout=self._k8s_timeout,
                ),
            )
            self._require_owned_admin_secret(
                existing,
                secret_name,
                ns,
                lifecycle_id,
            )
            return secret_name

        ownership = self._generated_admin_secret_labels(secret_name)
        annotations = self._provenance_annotations() or {_LIFECYCLE_ANNOTATION: lifecycle_id}
        secret = client.V1Secret(
            metadata=client.V1ObjectMeta(
                name=secret_name,
                namespace=ns,
                labels=ownership,
                annotations=annotations,
            ),
            string_data={ADMIN_API_KEY_SECRET_DATA_KEY: secrets.token_hex(32)},
            type="Opaque",
        )
        # The two logger.info calls below carry a bare `# nosemgrep`: the
        # logger-credential-disclosure rule matches the literal word "Secret" in
        # the message, but only the Secret's name and namespace (%s/%s) are
        # logged here — never the generated key value set above in string_data.
        self._assert_mutation_authority()
        try:
            self.core_v1.create_namespaced_secret(ns, secret, _request_timeout=self._k8s_timeout)
            self._confirm_created_resource(
                kind="secret",
                resource_name=secret_name,
                read_resource=partial(
                    self.core_v1.read_namespaced_secret,
                    secret_name,
                    ns,
                    _request_timeout=self._k8s_timeout,
                ),
                delete_resource=partial(
                    self.core_v1.delete_namespaced_secret,
                    secret_name,
                    ns,
                    _request_timeout=self._k8s_timeout,
                ),
            )
            logger.info("Provisioned proxy admin-key Secret %s/%s", ns, secret_name)  # nosemgrep
        except ApiException as e:
            if e.status != 409:
                raise
            existing = self.core_v1.read_namespaced_secret(
                secret_name,
                ns,
                _request_timeout=self._k8s_timeout,
            )
            existing = self._authorize_resource(
                existing,
                kind="secret",
                resource_name=secret_name,
                patch_metadata=partial(
                    self.core_v1.patch_namespaced_secret,
                    secret_name,
                    ns,
                    _request_timeout=self._k8s_timeout,
                ),
                read_resource=lambda: self.core_v1.read_namespaced_secret(
                    secret_name, ns, _request_timeout=self._k8s_timeout
                ),
                delete_resource=partial(
                    self.core_v1.delete_namespaced_secret,
                    secret_name,
                    ns,
                    _request_timeout=self._k8s_timeout,
                ),
            )
            try:
                self._require_owned_admin_secret(
                    existing,
                    secret_name,
                    ns,
                    lifecycle_id,
                )
            except AdminApiKeySecretError as error:
                raise AdminApiKeySecretError(
                    secret_name,
                    "a concurrent conventional Secret lacks matching lifecycle provenance",
                ) from error
            logger.info("Proxy admin-key Secret %s/%s exists", ns, secret_name)  # nosemgrep
        return secret_name

    def _create_pd_proxy(
        self, name: str, ns: str, spec: dict[str, Any], endpoint: dict[str, Any]
    ) -> None:
        """Materialize the prefill-decode proxy front for a disaggregated endpoint.

        Disaggregated and ``both`` modes are fronted by a lightweight proxy that
        primes a prefill pod with each request and streams the answer from a
        decode pod. It materializes a ConfigMap, a proxy Deployment with at
        least one replica, and a Service whose selector matches only the proxy
        pods. The shared HTTPRoute attached to ``gco-system/gco-gateway`` sends
        ``/inference`` to ``gco-system/inference-proxy``; that authenticated
        platform proxy then reaches this internal ClusterIP Service.

        Every hop is verified HTTPS: the router binds pod loopback behind the
        pod's ``endpoint-tls-proxy`` sidecar (the Service publishes only that
        sidecar's port), and dials the role Services' sidecars by their fully
        qualified names, trusting only the GCO internal CA projected from the
        endpoint wildcard Secret.

        Before those resources are created, a user-named
        ``mooncake.proxy.admin_api_key_secret`` is verified to contain a usable
        ``ADMIN_API_KEY``. When no Secret is named, the monitor auto-provisions
        a generated ``{name}-admin`` Secret instead. A missing or empty named
        Secret rejects the proxy; the key itself reaches the container only as
        a Secret reference at pod start and is never written to the spec or a
        command argument.

        Creation is idempotent at the API boundary: an already-present
        Deployment is merge-patched to the desired shape and an already-present
        ClusterIP Service is moved to the TLS port if it predates it. No
        endpoint Ingress, Gateway or HTTPRoute is created; the Ingresses older
        releases created are deleted with the endpoint (see
        :func:`_legacy_ingress_names`).

        Args:
            name: The endpoint name.
            ns: The namespace to materialize into.
            spec: The endpoint spec; ``spec["mooncake"]`` supplies the proxy
                image and behavior.
            endpoint: The endpoint record. Legacy per-endpoint routing metadata
                is ignored because the shared platform HTTPRoute owns the prefix.

        Raises:
            AdminApiKeySecretError: If the admin key Secret is missing, names no
                Secret, or holds an empty ``ADMIN_API_KEY``. No proxy resource
                is created in that case.
        """
        mooncake = spec.get("mooncake") or {}
        proxy = mooncake.get("proxy") or {}
        proxy_name = f"{name}-proxy"
        lifecycle_id = endpoint.get("lifecycle_id")
        if not isinstance(lifecycle_id, str) or not lifecycle_id:
            raise AdminApiKeySecretError(
                None,
                "endpoint record has no immutable lifecycle identity",
            )

        # The proxy fronts a privileged admin path, so it never starts without a
        # usable admin key. When the spec names a Secret it must already exist
        # and be non-empty (the deployment is rejected otherwise); when it names
        # none, a per-endpoint admin-key Secret is auto-provisioned with a
        # generated key. Either way the key reaches the container only by Secret
        # reference.
        admin_secret_name = self._ensure_admin_api_key_secret(
            name,
            proxy,
            ns,
            lifecycle_id,
        )

        # Read first: in the steady state the proxy exists and is converged by
        # the merge patch below, with no create attempt. A proxy an earlier
        # release created keeps the environment that release gave it.
        existing = self._get_deployment(proxy_name, ns)
        proxy_env = build_pd_proxy_config(
            mooncake, released_layout=_carries_released_pd_proxy_env(existing)
        )
        container_env = [client.V1EnvVar(name=k, value=v) for k, v in proxy_env.items()]
        # Deliver the admin key by Secret reference only — its value is never
        # placed on the spec or a command argument.
        container_env.append(
            client.V1EnvVar(
                name=PD_PROXY_ADMIN_API_KEY_ENV,
                value_from=client.V1EnvVarSource(
                    secret_key_ref=client.V1SecretKeySelector(
                        name=admin_secret_name,
                        key=ADMIN_API_KEY_SECRET_DATA_KEY,
                    )
                ),
            )
        )

        # The proxy fronts at least one replica; a spec may ask for more.
        replicas = _pd_proxy_replicas(mooncake)

        labels = {
            "app": proxy_name,
            "project": "gco",
            "gco.io/type": "inference",
            "gco.io/role": PD_PROXY_ROLE_LABEL,
        }

        # The proxy reaches prefill and decode through their per-role Services
        # over verified HTTPS (their TLS sidecars, trusting only the GCO
        # internal CA) and listens on loopback PD_PROXY_PORT behind its own
        # sidecar for requests from the authenticated API proxy. Routing via
        # Services means only Ready role pods receive traffic.
        container_env.extend(
            [
                client.V1EnvVar(name=PD_PROXY_HOST_ENV, value=PD_PROXY_BIND_HOST),
                client.V1EnvVar(name=PD_PROXY_PORT_ENV, value=str(PD_PROXY_PORT)),
                client.V1EnvVar(
                    name=PD_PROXY_PREFILL_URL_ENV, value=_role_service_url(name, ns, "prefill")
                ),
                client.V1EnvVar(
                    name=PD_PROXY_DECODE_URL_ENV, value=_role_service_url(name, ns, "decode")
                ),
                client.V1EnvVar(name=PD_PROXY_CA_FILE_ENV, value=PD_PROXY_CA_FILE),
            ]
        )

        # Ship the proxy program to the pod as a ConfigMap and run it from there.
        self._ensure_pd_proxy_configmap(name, ns)
        proxy_volume_name = "pd-proxy-script"

        container = client.V1Container(
            name=PD_PROXY_CONTAINER,
            image=proxy.get("image"),
            command=["python3", PD_PROXY_SCRIPT_PATH],
            ports=[client.V1ContainerPort(container_port=PD_PROXY_PORT)],
            env=container_env if container_env else None,
            resources=client.V1ResourceRequirements(
                requests={"cpu": "250m", "memory": "256Mi"},
                limits={"cpu": "1", "memory": "1Gi"},
            ),
            volume_mounts=[
                client.V1VolumeMount(
                    name=proxy_volume_name,
                    mount_path=PD_PROXY_CONFIG_MOUNT_DIR,
                    read_only=True,
                ),
                client.V1VolumeMount(
                    name=INTERNAL_CA_VOLUME,
                    mount_path=INTERNAL_CA_MOUNT_DIR,
                    read_only=True,
                ),
            ],
            readiness_probe=_pd_proxy_health_probe(liveness=False),
            liveness_probe=_pd_proxy_health_probe(liveness=True),
        )
        sidecar = build_endpoint_tls_proxy(PD_PROXY_PORT, _tls_proxy_config_map_name(name))
        # Provenance (lifecycle, Region generation, leader epoch) lives on the
        # Deployment's own metadata only. This Deployment is merge-patched on
        # every pass, so a leader epoch on the pod template would roll every
        # proxy, cutting long streams, each time leadership moves. The merge
        # patch leaves the template annotations it does not name untouched,
        # so a proxy an earlier release stamped keeps its own.
        template_annotations = _endpoint_tls_pod_annotations(None, sidecar)

        deployment = client.V1Deployment(
            metadata=client.V1ObjectMeta(
                name=proxy_name,
                namespace=ns,
                labels=self._owned_labels(labels),
                annotations=self._provenance_annotations(),
            ),
            spec=client.V1DeploymentSpec(
                replicas=replicas,
                selector=client.V1LabelSelector(match_labels={"app": proxy_name}),
                template=client.V1PodTemplateSpec(
                    metadata=client.V1ObjectMeta(
                        labels=dict(labels), annotations=template_annotations
                    ),
                    spec=client.V1PodSpec(
                        service_account_name="gco-service-account",
                        automount_service_account_token=False,
                        termination_grace_period_seconds=MODEL_POD_TERMINATION_GRACE_SECONDS,
                        containers=[container, sidecar.container],
                        volumes=[
                            client.V1Volume(
                                name=proxy_volume_name,
                                config_map=client.V1ConfigMapVolumeSource(
                                    name=f"{name}-pd-proxy",
                                    default_mode=0o555,
                                ),
                            ),
                            # A separate projection of only the CA certificate
                            # from the wildcard Secret the sidecar mounts whole.
                            client.V1Volume(
                                name=INTERNAL_CA_VOLUME,
                                secret=client.V1SecretVolumeSource(
                                    secret_name=ENDPOINT_TLS_SECRET,
                                    items=[
                                        client.V1KeyToPath(
                                            key=INTERNAL_CA_KEY,
                                            path=INTERNAL_CA_KEY,
                                        )
                                    ],
                                    default_mode=0o444,
                                ),
                            ),
                            *sidecar.volumes,
                        ],
                    ),
                ),
            ),
        )

        if existing is None:
            self._assert_mutation_authority()
            try:
                self.apps_v1.create_namespaced_deployment(
                    ns, deployment, _request_timeout=self._k8s_timeout
                )
                self._confirm_created_resource(
                    kind="deployment",
                    resource_name=proxy_name,
                    read_resource=partial(
                        self.apps_v1.read_namespaced_deployment,
                        proxy_name,
                        ns,
                        _request_timeout=self._k8s_timeout,
                    ),
                    delete_resource=partial(
                        self.apps_v1.delete_namespaced_deployment,
                        proxy_name,
                        ns,
                        _request_timeout=self._k8s_timeout,
                    ),
                )
                logger.info("Created proxy deployment %s/%s", ns, proxy_name)
            except ApiException as error:
                if error.status != 409:
                    raise
                existing = self._get_deployment(proxy_name, ns)
                if existing is None:
                    raise ReconcileFencedError(
                        "proxy deployment disappeared during reconciliation"
                    ) from error
        if existing is not None:
            _metadata, _annotations, _uid, resource_version = self._object_metadata(existing)
            present(deployment.metadata, "deployment.metadata").resource_version = resource_version
            live_stamp = _pod_template_annotations(existing).get(
                ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION
            )
            if live_stamp is not None and sidecar.matches_stamp(live_stamp):
                # Keep the stamp an earlier release wrote for this same sidecar:
                # rewriting it would change the pod template and roll the proxy.
                template_annotations[ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION] = live_stamp
                present(deployment.spec, "deployment.spec").template.metadata = client.V1ObjectMeta(
                    labels=dict(labels), annotations=template_annotations
                )
            self._assert_mutation_authority()
            # A JSON merge patch replaces the containers and volumes lists
            # wholesale (a strategic merge would key them by name and merge each
            # entry, keeping a stale tcpSocket beside the new exec handler,
            # which the API rejects). Maps still merge, so annotations such as
            # a rollout-restart stamp survive.
            self.apps_v1.patch_namespaced_deployment(
                proxy_name,
                ns,
                body=deployment,
                _content_type="application/merge-patch+json",
                _request_timeout=self._k8s_timeout,
            )
            logger.info("Reconciled proxy deployment %s/%s", ns, proxy_name)

        self._create_proxy_service(proxy_name, ns)

    def _ensure_pd_proxy_configmap(self, name: str, ns: str) -> None:
        """Publish the PD proxy program to the pod as a ConfigMap.

        The proxy program (``mooncake_pd_proxy.py``) ships in this image
        alongside the monitor; its source is read here and mounted into the
        ``{name}-proxy`` pod, which runs it with ``python3`` from
        ``PD_PROXY_SCRIPT_PATH``. An existing ConfigMap is patched so the
        program tracks the running monitor build.
        """
        script = (Path(__file__).resolve().parent / PD_PROXY_SCRIPT_FILENAME).read_text(
            encoding="utf-8"
        )
        cm_name = f"{name}-pd-proxy"
        body = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(
                name=cm_name,
                namespace=ns,
                labels=self._owned_labels(
                    {
                        "app": f"{name}-proxy",
                        "project": "gco",
                        "gco.io/type": "inference",
                        "gco.io/role": PD_PROXY_ROLE_LABEL,
                    }
                ),
                annotations=self._provenance_annotations(),
            ),
            data={PD_PROXY_SCRIPT_FILENAME: script},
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
            self.core_v1.create_namespaced_config_map(ns, body, _request_timeout=self._k8s_timeout)
            self._confirm_created_resource(
                kind="configmap",
                resource_name=cm_name,
                read_resource=read_config_map,
                delete_resource=delete_config_map,
            )

        existing = self._read_or_create(read_config_map, create)
        if existing is None:
            logger.info("Created PD proxy ConfigMap %s/%s", ns, cm_name)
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
        present(body.metadata, "config_map.metadata").resource_version = resource_version
        self._assert_mutation_authority()
        self.core_v1.patch_namespaced_config_map(
            cm_name, ns, body, _request_timeout=self._k8s_timeout
        )
        logger.info("Updated PD proxy ConfigMap %s/%s", ns, cm_name)

    def _create_proxy_service(self, proxy_name: str, namespace: str) -> None:
        """Create the Service that fronts only the proxy pods.

        The selector is the ``{name}-proxy`` app label together with the proxy
        role marker, so the Service resolves exclusively to proxy pods and never
        to the prefill or decode role pods that share the namespace. It
        publishes only the proxy pods' TLS sidecar port.
        """
        service = client.V1Service(
            metadata=client.V1ObjectMeta(
                name=proxy_name,
                namespace=namespace,
                labels=self._owned_labels(
                    {
                        "app": proxy_name,
                        "project": "gco",
                        "gco.io/type": "inference",
                        "gco.io/role": PD_PROXY_ROLE_LABEL,
                    }
                ),
                annotations=self._provenance_annotations(),
            ),
            spec=client.V1ServiceSpec(
                selector=_inference_service_selector(
                    proxy_name, **{"gco.io/role": PD_PROXY_ROLE_LABEL}
                ),
                ports=_endpoint_service_ports(),
                type="ClusterIP",
            ),
        )

        read_service = partial(
            self.core_v1.read_namespaced_service,
            proxy_name,
            namespace,
            _request_timeout=self._k8s_timeout,
        )

        def create() -> None:
            self.core_v1.create_namespaced_service(
                namespace, service, _request_timeout=self._k8s_timeout
            )
            self._confirm_created_resource(
                kind="service",
                resource_name=proxy_name,
                read_resource=read_service,
                delete_resource=partial(
                    self.core_v1.delete_namespaced_service,
                    proxy_name,
                    namespace,
                    _request_timeout=self._k8s_timeout,
                ),
            )

        existing = self._read_or_create(read_service, create)
        if existing is None:
            logger.info("Created proxy service %s/%s", namespace, proxy_name)
            return
        existing = self._authorize_existing_service(proxy_name, namespace, existing)
        self._converge_service_ports(proxy_name, namespace, existing)
        logger.info("Proxy service %s/%s already exists", namespace, proxy_name)

    @staticmethod
    def _generated_admin_secret_labels(expected_name: str) -> dict[str, str]:
        """Return the schema-valid static provenance used by generated Secrets."""
        return {
            "app": expected_name,
            "project": "gco",
            "gco.io/type": "inference",
        }

    @classmethod
    def _is_monitor_owned_admin_secret(
        cls,
        secret: Any,
        expected_name: str,
        expected_lifecycle_id: str,
    ) -> bool:
        """Return whether a generated Secret is bound to this endpoint lifecycle."""
        metadata = getattr(secret, "metadata", None)
        labels = getattr(metadata, "labels", None)
        annotations = getattr(metadata, "annotations", None)
        return (
            labels == cls._generated_admin_secret_labels(expected_name)
            and isinstance(annotations, dict)
            and annotations.get("gco.io/lifecycle-id") == expected_lifecycle_id
        )

    @classmethod
    def _is_legacy_monitor_admin_secret(cls, secret: Any, expected_name: str) -> bool:
        """Recognize only the exact pre-v7 monitor-generated Secret shape."""
        metadata = getattr(secret, "metadata", None)
        labels = getattr(metadata, "labels", None)
        annotations = getattr(metadata, "annotations", None)
        lifecycle_annotation = (
            annotations.get("gco.io/lifecycle-id") if isinstance(annotations, dict) else None
        )
        secret_type = getattr(secret, "type", None)
        return (
            labels == cls._generated_admin_secret_labels(expected_name)
            and lifecycle_annotation is None
            and secret_type == "Opaque"  # nosec B105  # Kubernetes Secret type, not a credential
            and cls._secret_has_admin_api_key(secret)
        )

    def _adopt_legacy_admin_secret(
        self,
        secret: Any,
        secret_name: str,
        namespace: str,
        lifecycle_id: str,
    ) -> Any:
        """Patch exact legacy provenance and verify the persisted lifecycle annotation."""
        if not self._is_legacy_monitor_admin_secret(secret, secret_name):
            raise AdminApiKeySecretError(
                secret_name,
                "the conventional generated Secret has ambiguous ownership",
            )
        metadata = getattr(secret, "metadata", None)
        resource_version = getattr(metadata, "resource_version", None)
        if not isinstance(resource_version, str) or not resource_version:
            raise AdminApiKeySecretError(
                secret_name,
                "legacy generated Secret has no resource version for safe migration",
            )
        annotations = self._provenance_annotations() or {_LIFECYCLE_ANNOTATION: lifecycle_id}
        self._assert_mutation_authority()
        try:
            self.core_v1.patch_namespaced_secret(
                secret_name,
                namespace,
                body={
                    "metadata": {
                        "resourceVersion": resource_version,
                        "annotations": annotations,
                    }
                },
                _request_timeout=self._k8s_timeout,
            )
        except Exception as error:
            raise AdminApiKeySecretError(
                secret_name,
                "legacy generated Secret changed during lifecycle migration",
            ) from error
        adopted = self.core_v1.read_namespaced_secret(
            secret_name,
            namespace,
            _request_timeout=self._k8s_timeout,
        )
        if not self._is_monitor_owned_admin_secret(
            adopted,
            secret_name,
            lifecycle_id,
        ) or not self._secret_has_admin_api_key(adopted):
            raise AdminApiKeySecretError(
                secret_name,
                "legacy generated Secret migration could not be verified",
            )
        return adopted

    def _require_owned_admin_secret(
        self,
        secret: Any,
        secret_name: str,
        namespace: str,
        lifecycle_id: str,
    ) -> Any:
        """Accept current provenance or safely migrate one exact legacy shape."""
        if self._is_monitor_owned_admin_secret(
            secret,
            secret_name,
            lifecycle_id,
        ) and self._secret_has_admin_api_key(secret):
            return secret
        if self._is_legacy_monitor_admin_secret(secret, secret_name):
            return self._adopt_legacy_admin_secret(
                secret,
                secret_name,
                namespace,
                lifecycle_id,
            )
        raise AdminApiKeySecretError(
            secret_name,
            "the conventional generated Secret exists without matching lifecycle provenance",
        )
