"""The ``endpoint-tls-proxy`` sidecar every managed model pod carries.

The sidecar serves the ``gco-inference`` wildcard certificate on port 8443
and relays to the model server over loopback; model Services publish only
that port. This module renders the sidecar, its volumes and the digest
stamped on the pod template, publishes the sidecar program (``tls_proxy.py``)
as the endpoint's ``{name}-tls-proxy`` ConfigMap, and patches the sidecar into
an existing Deployment whose stamp does not match the rendered sidecar.
"""

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path
from typing import Any

from kubernetes import client
from kubernetes.client.exceptions import ApiException

from gco.k8s_objects import present
from gco.services.inference_monitor_authority import ResourceAuthorityMixin
from gco.services.inference_monitor_base import logger

# --- Endpoint TLS sidecar ----------------------------------------------------
#
# Every managed model pod (classic, canary, prefill, decode, store, and the PD
# proxy) carries an ``endpoint-tls-proxy`` sidecar that serves the
# ``gco-inference`` wildcard certificate on ENDPOINT_TLS_PORT and forwards the
# decrypted bytes to the pod's own server over loopback. Model Services publish
# only that port, so the inference proxy and the PD proxy reach a model solely
# over verified HTTPS, while the model server keeps its bind address, port, and
# probes: KV-transfer side channels and the kubelet still depend on them.
ENDPOINT_TLS_PROXY_CONTAINER = "endpoint-tls-proxy"
ENDPOINT_TLS_PORT = 8443
ENDPOINT_TLS_PORT_NAME = "https"
ENDPOINT_TLS_SECRET = "gco-inference-tls"  # nosec B105  # Kubernetes Secret name, not a credential
ENDPOINT_TLS_VOLUME = "endpoint-tls"
ENDPOINT_TLS_MOUNT_DIR = "/var/run/gco/tls"

# The sidecar runs the stdlib-only gco/services/tls_proxy.py source, shipped to
# the pod in a per-endpoint ``{name}-tls-proxy`` ConfigMap exactly like the PD
# proxy program. GCO's service images are linux/amd64 only, while managed model
# pods also land on arm64 (Graviton GPU) nodes, so the sidecar cannot reuse a
# service image; a plain multi-arch interpreter image plus the shipped source
# runs identically on both.
ENDPOINT_TLS_PROXY_SCRIPT_FILENAME = "tls_proxy.py"
ENDPOINT_TLS_PROXY_SCRIPT_VOLUME = "endpoint-tls-proxy-script"
ENDPOINT_TLS_PROXY_CONFIG_MOUNT_DIR = "/etc/gco-tls-proxy"
ENDPOINT_TLS_PROXY_SCRIPT_PATH = (
    f"{ENDPOINT_TLS_PROXY_CONFIG_MOUNT_DIR}/{ENDPOINT_TLS_PROXY_SCRIPT_FILENAME}"
)

# Official Docker Library Python image (ECR Public mirror) for that sidecar.
# Keep the readable release tag and immutable OCI image-index digest together:
# both amd64 and arm64 model nodes resolve through this single verified index.
# The minor version must satisfy tls_proxy.py (it uses Python 3.14 syntax).
ENDPOINT_TLS_PROXY_IMAGE = (
    "public.ecr.aws/docker/library/python:3.14.10-slim@"
    "sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604"
)
ENDPOINT_TLS_PROXY_IMAGE_ENV = "ENDPOINT_TLS_PROXY_IMAGE"

# The image defaults to root and the sidecar needs no identity or writable
# path, so it runs as a fixed unprivileged UID. The Secret and ConfigMap
# volumes are world-readable (0444) because model pods carry no fsGroup: GCO
# does not own the model image's users.
ENDPOINT_TLS_PROXY_UID = 65532

# Model pods stop within the Kubernetes default grace period, stated explicitly
# so the sidecar's drain budget is derived from it: the sidecar and the model
# server receive SIGTERM together, and the sidecar keeps relaying accepted
# streams for ENDPOINT_TLS_PROXY_DRAIN_SECONDS, then exits before the kubelet's
# SIGKILL. No preStop sleep: the model server stops accepting at SIGTERM too, so
# holding the TLS listener open longer would only accept doomed connections.
MODEL_POD_TERMINATION_GRACE_SECONDS = 30
ENDPOINT_TLS_PROXY_DRAIN_SECONDS = MODEL_POD_TERMINATION_GRACE_SECONDS - 5

# The pods' service account carries IRSA / Pod Identity credentials; the
# sidecar needs none, so the credential webhook is told to skip it.
SKIP_CONTAINERS_ANNOTATION = "eks.amazonaws.com/skip-containers"

# Digest of the rendered sidecar and its volumes, stamped on the pod template.
# Reconcile patches a Deployment in place only when the stamp does not match the
# rendered sidecar (EndpointTLSProxy.matches_stamp), which is how endpoints
# created before the sidecar existed pick it up, and how an image override or
# model-port change reaches running pods without rewriting unchanged templates
# on every pass.
ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION = "gco.io/endpoint-tls-proxy-digest"


def _tls_proxy_config_map_name(name: str) -> str:
    """Name of the per-endpoint ConfigMap carrying the TLS sidecar program."""
    return f"{name}-tls-proxy"


def _endpoint_tls_proxy_image() -> str:
    """Return the TLS sidecar image: the env override or the pinned default."""
    override = os.environ.get(ENDPOINT_TLS_PROXY_IMAGE_ENV, "").strip()
    return override or ENDPOINT_TLS_PROXY_IMAGE


def _merge_skip_containers(existing: object) -> str:
    """Add the TLS sidecar to an ``eks.amazonaws.com/skip-containers`` value.

    The annotation is a comma-separated container list; entries already present
    (including the sidecar itself) are kept in order so the merge is idempotent.
    """
    names = [part.strip() for part in existing.split(",")] if isinstance(existing, str) else []
    merged = [part for part in names if part]
    if ENDPOINT_TLS_PROXY_CONTAINER not in merged:
        merged.append(ENDPOINT_TLS_PROXY_CONTAINER)
    return ",".join(merged)


def _reject_tls_port_collision(port: object) -> None:
    """Refuse a model port that would collide with the TLS sidecar listener.

    The sidecar and the model server share the pod's network namespace, so a
    model server on ENDPOINT_TLS_PORT could never start alongside it. Failing
    the render names the conflict instead of leaving a crash-looping pod.
    """
    if port == ENDPOINT_TLS_PORT:
        raise ValueError(
            f"endpoint port {ENDPOINT_TLS_PORT} is reserved for the model pod's TLS sidecar; "
            "serve the model on a different spec.port"
        )


# Every field kubernetes client 37.0.1's ``to_dict()`` emits for each model the
# sidecar renders, ``None`` when unset. GCO v8.23.0 and earlier hashed that form
# (v8.22.x under client 36.0.3, which lacks the fields in
# _CLIENT_37_ADDED_SIDECAR_FIELDS), so the shape of their digest followed the
# client's model schema. Frozen here, the stamps they wrote stay recognizable
# whatever client this monitor runs (see _released_tls_proxy_digests).
_CLIENT_37_SIDECAR_FIELDS: dict[str, tuple[str, ...]] = {
    model: tuple(fields.split())
    for model, fields in {
        "V1Container": (
            "args command env env_from image image_pull_policy lifecycle liveness_probe name"
            " ports readiness_probe resize_policy resources restart_policy restart_policy_rules"
            " security_context startup_probe stdin stdin_once termination_message_path"
            " termination_message_policy tty volume_devices volume_mounts working_dir"
        ),
        "V1EnvVar": "name value value_from",
        "V1Probe": (
            "_exec failure_threshold grpc http_get initial_delay_seconds period_seconds"
            " success_threshold tcp_socket termination_grace_period_seconds timeout_seconds"
        ),
        "V1TCPSocketAction": "host port",
        "V1ContainerPort": "container_port host_ip host_port name protocol",
        "V1ResourceRequirements": "claims limits requests",
        "V1SecurityContext": (
            "allow_privilege_escalation app_armor_profile capabilities privileged proc_mount"
            " read_only_root_filesystem run_as_group run_as_non_root run_as_user"
            " se_linux_options seccomp_profile windows_options"
        ),
        "V1Capabilities": "add drop",
        "V1SeccompProfile": "localhost_profile type",
        "V1VolumeMount": (
            "bind_mount_options mount_path mount_propagation name read_only recursive_read_only"
            " sub_path sub_path_expr"
        ),
        "V1Volume": (
            "aws_elastic_block_store azure_disk azure_file cephfs cinder config_map csi"
            " downward_api empty_dir ephemeral fc flex_volume flocker gce_persistent_disk"
            " git_repo glusterfs host_path image iscsi name nfs persistent_volume_claim"
            " photon_persistent_disk portworx_volume projected quobyte rbd scale_io secret"
            " storageos vsphere_volume"
        ),
        "V1SecretVolumeSource": "default_mode default_user items optional secret_name",
        "V1ConfigMapVolumeSource": "default_mode default_user items name optional",
    }.items()
}

# The fields above that client 37.0.1 added over 36.0.3.
_CLIENT_37_ADDED_SIDECAR_FIELDS = frozenset(
    {
        ("V1VolumeMount", "bind_mount_options"),
        ("V1SecretVolumeSource", "default_user"),
        ("V1ConfigMapVolumeSource", "default_user"),
    }
)

_CLIENT_36_SIDECAR_FIELDS: dict[str, tuple[str, ...]] = {
    model: tuple(name for name in fields if (model, name) not in _CLIENT_37_ADDED_SIDECAR_FIELDS)
    for model, fields in _CLIENT_37_SIDECAR_FIELDS.items()
}


@cache
def _wire_serializer() -> client.ApiClient:
    """A client used only for its serializer; it never sends a request."""
    return client.ApiClient()


def _sidecar_digest(rendered: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(rendered, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _released_to_dict(value: Any, fields: Mapping[str, tuple[str, ...]]) -> Any:
    """``value`` as a client's ``to_dict()`` rendered it, with ``fields`` per model.

    Raises:
        KeyError: For a model ``fields`` does not describe.
    """
    if isinstance(value, list | tuple):
        return [_released_to_dict(item, fields) for item in value]
    if isinstance(value, dict):
        return {key: _released_to_dict(item, fields) for key, item in value.items()}
    if value is None or isinstance(value, str | int | float):
        return value
    return {
        name: _released_to_dict(getattr(value, name, None), fields)
        for name in fields[type(value).__name__]
    }


def _released_tls_proxy_digests(
    container: client.V1Container, volumes: tuple[client.V1Volume, ...]
) -> frozenset[str]:
    """The digests GCO v8.22.x and v8.23.0 stamped for this same sidecar.

    Those releases hashed the client's ``to_dict()``, which lists every field
    the client declares, so one sidecar hashed differently under client 36.0.3
    (v8.22.x) and 37.0.1 (v8.23.0). Both forms are rebuilt from the frozen
    field lists; a sidecar holding a model those releases never rendered has no
    released digest.
    """
    digests = set()
    for fields in (_CLIENT_36_SIDECAR_FIELDS, _CLIENT_37_SIDECAR_FIELDS):
        try:
            rendered = {
                "container": _released_to_dict(container, fields),
                "volumes": _released_to_dict(volumes, fields),
                "termination_grace_period_seconds": MODEL_POD_TERMINATION_GRACE_SECONDS,
            }
        except KeyError:
            return frozenset()
        digests.add(_sidecar_digest(rendered))
    return frozenset(digests)


@dataclass(frozen=True)
class EndpointTLSProxy:
    """The TLS sidecar a managed model pod carries, with its volumes and digest."""

    container: client.V1Container
    volumes: tuple[client.V1Volume, ...]
    digest: str

    def matches_stamp(self, stamp: str | None) -> bool:
        """Whether a pod template stamped ``stamp`` already runs this sidecar.

        True for :attr:`digest`, and for the digest GCO v8.22.x or v8.23.0
        stamped for the same rendering: their digest followed the kubernetes
        client's model schema, and restamping would roll the pod for nothing.
        """
        return stamp == self.digest or stamp in _released_tls_proxy_digests(
            self.container, self.volumes
        )


def build_endpoint_tls_proxy(upstream_port: int, config_map_name: str) -> EndpointTLSProxy:
    """Render the ``endpoint-tls-proxy`` sidecar for one model pod.

    The sidecar serves the ``gco-inference-tls`` wildcard keypair on
    ENDPOINT_TLS_PORT and relays to ``127.0.0.1:upstream_port`` (the model
    server, or the PD router). It runs ``tls_proxy.py`` from the endpoint's
    ConfigMap on the pinned multi-arch Python image as a fixed unprivileged
    UID with a read-only root filesystem and no capabilities. Its probes are
    socket checks against its own listener only, so a slow model never restarts
    the sidecar and a sidecar fault never restarts the model. It requests a
    little CPU and memory (autoscaler Resource metrics need a request on every
    container) and is memory-limited but not CPU-limited, so CFS throttling
    never adds latency to streamed tokens.

    The digest covers everything rendered here plus the pod grace period, so a
    changed image, upstream port, or sidecar shape is detected on existing
    Deployments; the program's source is deliberately excluded (see
    :meth:`InferenceMonitor._ensure_tls_proxy_configmap`). It hashes the wire
    form, the JSON the API server receives with unset fields omitted, so a
    kubernetes client that declares new fields renders the same digest.
    """
    container = client.V1Container(
        name=ENDPOINT_TLS_PROXY_CONTAINER,
        image=_endpoint_tls_proxy_image(),
        image_pull_policy="IfNotPresent",
        command=["python3", ENDPOINT_TLS_PROXY_SCRIPT_PATH],
        env=[
            # The root filesystem is read-only; never try to write bytecode.
            client.V1EnvVar(name="PYTHONDONTWRITEBYTECODE", value="1"),
            client.V1EnvVar(name="TLS_PROXY_PORT", value=str(ENDPOINT_TLS_PORT)),
            client.V1EnvVar(name="TLS_PROXY_UPSTREAM_HOST", value="127.0.0.1"),
            client.V1EnvVar(name="TLS_PROXY_UPSTREAM_PORT", value=str(upstream_port)),
            client.V1EnvVar(name="GCO_TLS_CERT_FILE", value=f"{ENDPOINT_TLS_MOUNT_DIR}/tls.crt"),
            client.V1EnvVar(name="GCO_TLS_KEY_FILE", value=f"{ENDPOINT_TLS_MOUNT_DIR}/tls.key"),
            client.V1EnvVar(
                name="GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS",
                value=str(ENDPOINT_TLS_PROXY_DRAIN_SECONDS),
            ),
        ],
        ports=[
            client.V1ContainerPort(
                name=ENDPOINT_TLS_PORT_NAME,
                container_port=ENDPOINT_TLS_PORT,
                protocol="TCP",
            )
        ],
        resources=client.V1ResourceRequirements(
            requests={"cpu": "50m", "memory": "64Mi"},
            limits={"memory": "256Mi"},
        ),
        security_context=client.V1SecurityContext(
            allow_privilege_escalation=False,
            capabilities=client.V1Capabilities(drop=["ALL"]),
            privileged=False,
            read_only_root_filesystem=True,
            run_as_non_root=True,
            run_as_user=ENDPOINT_TLS_PROXY_UID,
            run_as_group=ENDPOINT_TLS_PROXY_UID,
            seccomp_profile=client.V1SeccompProfile(type="RuntimeDefault"),
        ),
        readiness_probe=client.V1Probe(
            tcp_socket=client.V1TCPSocketAction(port=ENDPOINT_TLS_PORT_NAME),
            period_seconds=5,
            timeout_seconds=3,
            failure_threshold=3,
        ),
        liveness_probe=client.V1Probe(
            tcp_socket=client.V1TCPSocketAction(port=ENDPOINT_TLS_PORT_NAME),
            initial_delay_seconds=10,
            period_seconds=15,
            timeout_seconds=5,
            failure_threshold=4,
        ),
        volume_mounts=[
            client.V1VolumeMount(
                name=ENDPOINT_TLS_VOLUME,
                mount_path=ENDPOINT_TLS_MOUNT_DIR,
                read_only=True,
            ),
            client.V1VolumeMount(
                name=ENDPOINT_TLS_PROXY_SCRIPT_VOLUME,
                mount_path=ENDPOINT_TLS_PROXY_CONFIG_MOUNT_DIR,
                read_only=True,
            ),
        ],
    )
    volumes = (
        client.V1Volume(
            name=ENDPOINT_TLS_VOLUME,
            secret=client.V1SecretVolumeSource(
                secret_name=ENDPOINT_TLS_SECRET,
                default_mode=0o444,
            ),
        ),
        client.V1Volume(
            name=ENDPOINT_TLS_PROXY_SCRIPT_VOLUME,
            config_map=client.V1ConfigMapVolumeSource(
                name=config_map_name,
                default_mode=0o444,
            ),
        ),
    )
    serializer = _wire_serializer()
    digest = _sidecar_digest(
        {
            "container": serializer.sanitize_for_serialization(container),
            "volumes": serializer.sanitize_for_serialization(list(volumes)),
            "terminationGracePeriodSeconds": MODEL_POD_TERMINATION_GRACE_SECONDS,
        }
    )
    return EndpointTLSProxy(container=container, volumes=volumes, digest=digest)


def _endpoint_tls_pod_annotations(
    existing: Mapping[str, str] | None, sidecar: EndpointTLSProxy
) -> dict[str, str]:
    """Pod-template annotations for a model pod carrying the TLS sidecar."""
    annotations = dict(existing or {})
    annotations[SKIP_CONTAINERS_ANNOTATION] = _merge_skip_containers(
        annotations.get(SKIP_CONTAINERS_ANNOTATION)
    )
    annotations[ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION] = sidecar.digest
    return annotations


def _endpoint_service_ports() -> list[client.V1ServicePort]:
    """The only port a model Service publishes: the pods' TLS sidecar."""
    return [
        client.V1ServicePort(
            name=ENDPOINT_TLS_PORT_NAME,
            port=ENDPOINT_TLS_PORT,
            target_port=ENDPOINT_TLS_PORT_NAME,
            protocol="TCP",
        )
    ]


def _service_publishes_only_tls(service: Any) -> bool:
    """Whether a live Service already exposes exactly the TLS sidecar port."""
    ports = getattr(getattr(service, "spec", None), "ports", None)
    if not isinstance(ports, list) or len(ports) != 1:
        return False
    [port] = ports
    return (
        getattr(port, "port", None) == ENDPOINT_TLS_PORT
        and getattr(port, "name", None) == ENDPOINT_TLS_PORT_NAME
        and getattr(port, "target_port", None) == ENDPOINT_TLS_PORT_NAME
        and (getattr(port, "protocol", None) or "TCP") == "TCP"
    )


def _model_server_port(containers: list[Any], fallback: int) -> int:
    """Return the port the live model container serves on, else ``fallback``.

    In-place reconciliation reads the port from the running template rather
    than the spec: only the image and replica count of an existing Deployment
    are reconciled, so the model keeps listening where it was created, and the
    sidecar must forward there.
    """
    for container in containers:
        if getattr(container, "name", None) != "inference":
            continue
        ports = getattr(container, "ports", None)
        for port in ports if isinstance(ports, list) else []:
            value = getattr(port, "container_port", None)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return fallback


class EndpointTLSMixin(ResourceAuthorityMixin):
    """Publishes the sidecar program and converges the sidecar on existing Deployments."""

    def _ensure_tls_proxy_configmap(self, name: str, ns: str) -> None:
        """Publish the TLS sidecar program for every pod of one endpoint.

        ``gco/services/tls_proxy.py`` ships in this image; its source is read
        here on every call (never copied) and published as the endpoint's
        ``{name}-tls-proxy`` ConfigMap, which each of the endpoint's model pods
        mounts at ``ENDPOINT_TLS_PROXY_CONFIG_MOUNT_DIR`` and runs with
        ``python3``. The ConfigMap is read first and written only when absent or
        stale, so the steady state costs one read per pass.

        A changed program reaches running sidecars on their next start: the
        source is deliberately not part of the pod-template digest, because a
        monitor upgrade must not roll every GPU model pod (each needs spare GPU
        capacity to surge and minutes to reload its model) for a sidecar change.
        """
        script = (Path(__file__).resolve().parent / ENDPOINT_TLS_PROXY_SCRIPT_FILENAME).read_text(
            encoding="utf-8"
        )
        cm_name = _tls_proxy_config_map_name(name)
        body = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(
                name=cm_name,
                namespace=ns,
                labels=self._owned_labels(
                    {"app": name, "project": "gco", "gco.io/type": "inference"}
                ),
                annotations=self._provenance_annotations(),
            ),
            data={ENDPOINT_TLS_PROXY_SCRIPT_FILENAME: script},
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
        try:
            existing = read_config_map()
        except ApiException as error:
            if error.status != 404:
                raise
            self._assert_mutation_authority()
            try:
                self.core_v1.create_namespaced_config_map(
                    ns, body, _request_timeout=self._k8s_timeout
                )
            except ApiException as create_error:
                if create_error.status != 409:
                    raise
                # A concurrent writer created it between the read and the
                # create; converge on whatever it wrote below.
                existing = read_config_map()
            else:
                self._confirm_created_resource(
                    kind="configmap",
                    resource_name=cm_name,
                    read_resource=read_config_map,
                    delete_resource=delete_config_map,
                )
                logger.info("Created TLS proxy ConfigMap %s/%s", ns, cm_name)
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
        if getattr(existing, "data", None) == body.data:
            return
        _metadata, _annotations, _uid, resource_version = self._object_metadata(existing)
        present(body.metadata, "config_map.metadata").resource_version = resource_version
        self._assert_mutation_authority()
        self.core_v1.patch_namespaced_config_map(
            cm_name, ns, body, _request_timeout=self._k8s_timeout
        )
        logger.info("Updated TLS proxy ConfigMap %s/%s", ns, cm_name)

    def _converge_endpoint_tls_proxy(
        self,
        deploy_name: str,
        namespace: str,
        deployment: Any,
        *,
        config_map_name: str,
        fallback_port: int,
    ) -> bool:
        """Give an existing model Deployment the current TLS sidecar, in place.

        Deployments created before the sidecar existed (or rendered with a
        different sidecar image or upstream port) are patched when the live pod
        template lacks the sidecar or carries an
        ``ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION`` that does not match it (see
        :meth:`EndpointTLSProxy.matches_stamp`: the stamp an earlier release
        wrote for the same sidecar matches, and is left in place). A strategic
        merge adds the sidecar container and its volumes by name, merges the
        annotations, and leaves the model container untouched: its image, port,
        and probes stay exactly as reconciled. The observed resourceVersion
        makes the patch a compare-and-swap; the resulting rollout replaces pods
        like any other template change.

        Args:
            deploy_name: The Deployment to converge.
            namespace: Its namespace.
            deployment: The authorized live Deployment.
            config_map_name: The endpoint's TLS program ConfigMap.
            fallback_port: The spec port, used when the live template does not
                show the model container's port.

        Returns:
            ``True`` when the Deployment was patched.

        Raises:
            ValueError: If the model serves on the sidecar's own port.
        """
        template = getattr(getattr(deployment, "spec", None), "template", None)
        raw_annotations = getattr(getattr(template, "metadata", None), "annotations", None)
        annotations = dict(raw_annotations) if isinstance(raw_annotations, dict) else {}
        raw_containers = getattr(getattr(template, "spec", None), "containers", None)
        containers = list(raw_containers) if isinstance(raw_containers, list) else []

        upstream_port = _model_server_port(containers, fallback_port)
        _reject_tls_port_collision(upstream_port)
        sidecar = build_endpoint_tls_proxy(upstream_port, config_map_name)
        has_sidecar = any(
            getattr(container, "name", None) == ENDPOINT_TLS_PROXY_CONTAINER
            for container in containers
        )
        if has_sidecar and sidecar.matches_stamp(
            annotations.get(ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION)
        ):
            return False

        _metadata, _annotations, _uid, resource_version = self._object_metadata(deployment)
        body: dict[str, Any] = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            SKIP_CONTAINERS_ANNOTATION: _merge_skip_containers(
                                annotations.get(SKIP_CONTAINERS_ANNOTATION)
                            ),
                            ENDPOINT_TLS_PROXY_DIGEST_ANNOTATION: sidecar.digest,
                        }
                    },
                    "spec": {
                        "terminationGracePeriodSeconds": MODEL_POD_TERMINATION_GRACE_SECONDS,
                        "containers": [sidecar.container],
                        "volumes": list(sidecar.volumes),
                    },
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
        logger.info("Rolled the TLS sidecar into deployment %s/%s", namespace, deploy_name)
        return True
