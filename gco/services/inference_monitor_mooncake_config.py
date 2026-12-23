"""How Mooncake role pods are configured: pure functions, no API calls.

Renders the vLLM ``--kv-transfer-config`` connector for each worker role (each
store connector namespaced by its endpoint's ``cache_prefix``) and the role
arguments that carry it, the ``mooncake.json`` transport configuration
mounted into role pods and its digest, the per-worker KV-transfer bootstrap
ports, and the EFA placement of role pods that transfer over RDMA. The ports,
node labels and environment variable names defined here are shared with the
Deployment renderer, the PD proxy and the shared master.
"""

import hashlib
import json
from typing import Any

from kubernetes import client

from gco.services.inference_monitor_tls import ENDPOINT_TLS_PORT, ENDPOINT_TLS_PROXY_CONTAINER

# Valid TCP port boundaries for KV-transfer bootstrap ports.
MIN_BOOTSTRAP_PORT = 1024
MAX_BOOTSTRAP_PORT = 65535

# vLLM kv_role for each worker role: prefill produces KV, decode consumes it,
# and a single-instance store node both produces and consumes.
_KV_ROLE_BY_WORKER_ROLE = {
    "prefill": "kv_producer",
    "decode": "kv_consumer",
    "single": "kv_both",
}

# The worker roles each mooncake mode supports. Disaggregated and both split
# work across prefill/decode; store runs a single kv_both instance.
_WORKER_ROLES_BY_MODE = {
    "disaggregated": {"prefill", "decode"},
    "store": {"single"},
    "both": {"prefill", "decode"},
}

# The EFA RDMA fabric is advertised as a Kubernetes extended resource, gated by
# a node taint, and selected through a node label. KV cache transfer over
# RoCE only runs on nodes that carry all three.
EFA_RESOURCE_NAME = "vpc.amazonaws.com/efa"
EFA_NODE_SELECTOR_KEY = "efa"
EFA_NODE_SELECTOR_VALUE = "true"

# Mooncake KV-transfer role pods are pinned to a dedicated EFA NodePool
# (mooncake-efa-pool, manifest 46-nodepool-mooncake-efa.yaml) that only offers
# instance families with >=80GB of GPU memory and FP8-capable Hopper/Blackwell
# GPUs. The shared training EFA pool (43-nodepool-efa.yaml) also offers p4d
# (A100 40GB, Ampere, no FP8), which is too small for many disaggregated/store
# models and can be selected by Karpenter whenever a pod asks only for efa=true.
# Selecting this extra label keeps role pods off p4d without disturbing the
# training pool. The value must match the label on the dedicated NodePool.
MOONCAKE_EFA_NODE_SELECTOR_KEY = "mooncake-efa"
MOONCAKE_EFA_NODE_SELECTOR_VALUE = "true"

# The shared per-region Mooncake master exposes its RPC service and the
# built-in HTTP metadata server on these fixed ports.
MOONCAKE_MASTER_RPC_PORT = 50051
MOONCAKE_METADATA_PORT = 8080
MOONCAKE_MASTER_SERVICE = "mooncake-master"


# Default base port for the KV-transfer bootstrap handshake (VLLM_MOONCAKE_
# BOOTSTRAP_PORT) and the span of per-worker ports derived from it. vLLM assigns
# each worker base_port + dp_rank * tp_size + tp_rank, so the intra-namespace
# allow rule opens a contiguous window starting at the base port. A spec may
# override the base via mooncake.transfer.bootstrap_base_port.
MOONCAKE_BOOTSTRAP_BASE_PORT = 8998
MOONCAKE_BOOTSTRAP_PORT_SPAN = 100

# Environment variable through which each role pod receives the KV-transfer
# bootstrap base port. vLLM derives per-worker ports (base + dp_rank * tp_size +
# tp_rank) from it, so prefill and decode agree on the handshake ports.
VLLM_MOONCAKE_BOOTSTRAP_PORT_ENV = "VLLM_MOONCAKE_BOOTSTRAP_PORT"

# Each role pod reads the shared transport settings (metadata-server address,
# protocol, device) from the rendered mooncake.json. The per-endpoint
# ``{name}-mooncake`` ConfigMap is mounted read-only at the directory below, and
# the connector is pointed at the file through MOONCAKE_CONFIG_PATH.
MOONCAKE_CONFIG_PATH_ENV = "MOONCAKE_CONFIG_PATH"
MOONCAKE_CONFIG_MOUNT_DIR = "/etc/mooncake"
MOONCAKE_CONFIG_FILE_PATH = f"{MOONCAKE_CONFIG_MOUNT_DIR}/mooncake.json"


# Digest of the rendered ``mooncake.json``, stamped on every Mooncake role pod
# template. The connectors read the file once at start-up, so re-rendering the
# ConfigMap alone (``configure-store``, a transport change) would leave running
# pods on the old configuration; a differing digest patches the template and
# rolls the role, the same way the sidecar digest does.
MOONCAKE_CONFIG_DIGEST_ANNOTATION = "gco.io/mooncake-config-digest"

# The vLLM argument that carries each role's connector configuration. The
# Deployment renderer appends it, with the value build_kv_transfer_config
# returns, after any operator arguments, so the last occurrence is GCO's.
KV_TRANSFER_CONFIG_FLAG = "--kv-transfer-config"


def mooncake_store_cache_prefix(endpoint_name: str) -> str:
    """Return the ``cache_prefix`` an endpoint's ``MooncakeStoreConnector`` gets.

    vLLM v0.35.0 builds every Mooncake store key from this prefix, the last
    path component of the model name, the TP/PCP/DCP/PP layout and the block
    hash (``mooncake_store/layout.py`` ``PoolKey.build_prefix``), and documents the
    prefix as what keeps deployments that share one master apart. GCO runs one
    master per Region for every store endpoint there, so without a prefix two
    endpoints whose models end in the same name would load each other's KV.

    The endpoint name is unique among a deployment's endpoints and the same
    for an endpoint's prefill, decode and store pods, in every Region and
    across restarts, so those pods share their entries and no other endpoint
    reads them. vLLM derives a value only for the literal ``"auto"`` and uses
    any other string verbatim, so the fixed ``endpoint-`` part keeps a valid
    endpoint named ``auto`` from turning on that derivation.
    """
    return f"endpoint-{endpoint_name}"


def converged_kv_transfer_args(args: list[str] | None, kv_transfer_config: str) -> list[str] | None:
    """Return ``args`` with GCO's ``--kv-transfer-config`` value set to ``kv_transfer_config``.

    The last :data:`KV_TRANSFER_CONFIG_FLAG` is GCO's (see the constant). Its
    value is compared as JSON, so key order and spacing do not count. A list
    without the flag gets the flag and the value appended, and a list that
    ends with the flag gets the value, as the renderer would have written it.

    Returns:
        The new argument list, or ``None`` when the value already matches.
    """
    current = list(args or [])
    if KV_TRANSFER_CONFIG_FLAG not in current:
        return [*current, KV_TRANSFER_CONFIG_FLAG, kv_transfer_config]
    value_index = len(current) - current[::-1].index(KV_TRANSFER_CONFIG_FLAG)
    if value_index == len(current):
        return [*current, kv_transfer_config]
    try:
        unchanged = json.loads(current[value_index]) == json.loads(kv_transfer_config)
    except ValueError:
        unchanged = False
    if unchanged:
        return None
    current[value_index] = kv_transfer_config
    return current


def _resolved_mooncake_transfer(mooncake: dict[str, Any]) -> tuple[str, str]:
    """Resolve the persisted transfer intent and optional network device.

    GCO's spec deliberately uses ``rdma`` as the portable high-performance
    intent because the mounted Mooncake store configuration accepts
    ``rdma|tcp``. On AWS, role pods with that intent are placed on EFA nodes,
    so :func:`build_kv_transfer_config` translates it to vLLM's explicit
    ``mooncake_protocol=efa`` at the point-to-point connector boundary.
    """
    transfer = mooncake.get("transfer", {})
    if not isinstance(transfer, dict):
        raise ValueError("mooncake.transfer must be a mapping")

    protocol = transfer.get("protocol", "rdma")
    if protocol not in {"rdma", "tcp"}:
        raise ValueError(
            f"mooncake.transfer.protocol must be one of {{rdma, tcp}}, got {protocol!r}"
        )
    device_name = transfer.get("device_name", "")
    if not isinstance(device_name, str):
        raise ValueError(f"mooncake.transfer.device_name must be a string, got {device_name!r}")
    return protocol, device_name


def build_kv_transfer_config(mooncake: dict[str, Any], role: str, *, endpoint_name: str) -> str:
    """Return the JSON string for vLLM's ``--kv-transfer-config``.

    Translates a mooncake spec block plus a worker role into the connector
    configuration vLLM expects:

    - ``disaggregated`` emits a ``MooncakeConnector``.
    - ``store`` emits a ``MooncakeStoreConnector``.
    - ``both`` emits a ``MultiConnector`` wrapping a ``MooncakeConnector``
      (index 0) followed by a ``MooncakeStoreConnector`` (index 1), both
      sharing the role's ``kv_role``.

    Every point-to-point ``MooncakeConnector`` receives explicit
    ``kv_connector_extra_config``. GCO's default/high-performance ``rdma``
    intent maps to Mooncake's AWS-specific ``efa`` protocol because the same
    pod is pinned to the EFA node pool; ``tcp`` remains an explicit fallback.
    ``device_name`` is forwarded verbatim, with an empty string requesting
    Mooncake/libfabric auto-detection.

    Every ``MooncakeStoreConnector`` receives the endpoint's
    :func:`mooncake_store_cache_prefix` as its ``cache_prefix``, the same for
    each of the endpoint's roles, so the endpoint's pods share their store
    entries and no other endpoint on the Region's master reads them. The
    point-to-point ``MooncakeConnector`` takes no prefix: it hands KV from a
    prefill pod to a decode pod directly, without store keys.

    The emitted ``kv_role`` is ``kv_producer`` for prefill, ``kv_consumer``
    for decode, and ``kv_both`` for a single store instance.

    Args:
        mooncake: The ``spec["mooncake"]`` block; its ``mode`` selects the
            connector shape and its optional ``transfer`` block selects the
            protocol/device.
        role: One of ``"prefill"``, ``"decode"``, or ``"single"``.
        endpoint_name: The endpoint the role belongs to.

    Returns:
        A JSON object string parseable by vLLM.

    Raises:
        ValueError: If the ``(mode, role)`` combination or transfer settings
            are unsupported. No configuration is emitted in that case.
    """
    mode = mooncake.get("mode")
    supported_roles = _WORKER_ROLES_BY_MODE.get(mode) if isinstance(mode, str) else None
    if supported_roles is None or role not in supported_roles:
        raise ValueError(f"Unsupported (mode, role) pair: ({mode!r}, {role!r})")

    kv_role = _KV_ROLE_BY_WORKER_ROLE[role]
    store_connector = {
        "kv_connector": "MooncakeStoreConnector",
        "kv_role": kv_role,
        "kv_connector_extra_config": {"cache_prefix": mooncake_store_cache_prefix(endpoint_name)},
    }

    if mode == "store":
        return json.dumps(store_connector)

    protocol, device_name = _resolved_mooncake_transfer(mooncake)
    connector = {
        "kv_connector": "MooncakeConnector",
        "kv_role": kv_role,
        "kv_connector_extra_config": {
            "mooncake_protocol": "efa" if protocol == "rdma" else "tcp",
            "device_name": device_name,
        },
    }
    if mode == "disaggregated":
        return json.dumps(connector)

    # mode == "both": MultiConnector chains transfer then store.
    return json.dumps(
        {
            "kv_connector": "MultiConnector",
            "kv_role": kv_role,
            "kv_connector_extra_config": {"connectors": [connector, store_connector]},
        }
    )


def bootstrap_port_for_worker(base_port: int, dp_rank: int, tp_size: int, tp_rank: int) -> int:
    """Compute the bootstrap port for a ``(dp_rank, tp_rank)`` worker.

    The port is ``base_port + dp_rank * tp_size + tp_rank``. For a fixed
    ``base_port`` and ``tp_size`` distinct ``(dp_rank, tp_rank)`` pairs map to
    distinct ports.

    Args:
        base_port: The base bootstrap port for the endpoint.
        dp_rank: The data-parallel rank of the worker (``>= 0``).
        tp_size: The tensor-parallel world size (``>= 1``).
        tp_rank: The tensor-parallel rank within the worker (``0 <= tp_rank < tp_size``).

    Returns:
        The TCP port assigned to the worker.

    Raises:
        ValueError: If the computed port falls outside the valid range
            ``1024..65535``. No port is assigned in that case.
    """
    port = base_port + dp_rank * tp_size + tp_rank
    if port < MIN_BOOTSTRAP_PORT or port > MAX_BOOTSTRAP_PORT:
        raise ValueError(
            f"Computed bootstrap port {port} is outside the valid range "
            f"{MIN_BOOTSTRAP_PORT}..{MAX_BOOTSTRAP_PORT}"
        )
    return port


def render_mooncake_config(
    mooncake: dict[str, Any], region_services: dict[str, Any]
) -> dict[str, Any]:
    """Render the ``mooncake.json`` contents mounted into each vLLM pod.

    The returned dict is written verbatim to a ConfigMap and mounted at the
    path named by ``MOONCAKE_CONFIG_PATH``. It always carries the metadata
    server and the RDMA/TCP transport settings (``protocol`` and
    ``device_name``); the key-value store's master address and pool sizes are
    layered on only when the store is enabled.

    vLLM's ``MooncakeStoreConfig.from_file`` reads a fixed set of keys and
    ignores any other. The spec's deprecated ``store.cold_tier_enabled`` and
    ``store.offload`` are therefore not rendered: no key in that set names an
    S3 tier, and the store vLLM embeds in each role pod is set up without
    offload.

    Resolution of in-region addresses is the caller's responsibility: this
    function consumes already-resolved values from ``region_services`` and
    performs no lookups of its own.

    Args:
        mooncake: The ``spec["mooncake"]`` block.
        region_services: Resolved in-region addresses, e.g.::

            {
                "metadata_server": "http://mooncake-master:8080/metadata",
                "master_server_address": "mooncake-master:50051",
            }

            ``master_server_address`` is required when the store is enabled.

    Returns:
        The ``mooncake.json`` contents as a dict, where:

        - ``metadata_server``, ``protocol`` and ``device_name`` are always
          present.
        - ``master_server_address``, ``global_segment_size`` and
          ``local_buffer_size`` are present only when the store is enabled.
    """
    protocol, device_name = _resolved_mooncake_transfer(mooncake)
    store = mooncake.get("store", {})
    cfg: dict[str, Any] = {
        "metadata_server": region_services["metadata_server"],
        "protocol": protocol,
        "device_name": device_name,
    }
    if store.get("enabled"):
        cfg["master_server_address"] = region_services["master_server_address"]
        # The store runs embedded in each vLLM pod (every rank contributes
        # `global_segment_size` to the shared pool; GCO's per-region
        # mooncake-master is only the metadata/master coordinator, not a
        # standalone store that owns the pool). Embedded mode rejects a zero
        # segment, so default to 4 GiB (the upstream default) when the spec
        # does not set one; an operator can tune it via configure-store.
        cfg["global_segment_size"] = store.get("global_segment_size", "4294967296")
        cfg["local_buffer_size"] = store.get("local_buffer_size", "2147483648")
    return cfg


def mooncake_config_digest(cfg: dict[str, Any]) -> str:
    """Return the stable digest of a rendered ``mooncake.json``.

    Keys are sorted and separators fixed so the same configuration always
    hashes identically across passes and monitor replicas; the value is what
    :data:`MOONCAKE_CONFIG_DIGEST_ANNOTATION` carries on role pod templates.
    """
    encoded = json.dumps(cfg, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def apply_efa_scheduling(mooncake: dict[str, Any], pod_spec: client.V1PodSpec) -> None:
    """Place a role pod on the EFA RDMA fabric when transfer runs over RDMA.

    KV cache transfer over RoCE only runs on EFA-enabled nodes, which carry a
    ``vpc.amazonaws.com/efa`` taint, advertise the ``vpc.amazonaws.com/efa``
    extended resource, and are labelled ``efa=true``. When the transfer
    protocol is ``rdma`` this mutates ``pod_spec`` in place to:

    - add a ``vpc.amazonaws.com/efa`` toleration (in addition to any existing
      tolerations such as the GPU one),
    - add an ``efa=true`` node selector plus a ``mooncake-efa=true`` node
      selector (merged with any existing selectors), and
    - request at least one ``vpc.amazonaws.com/efa`` device on the pod's
      workload containers (never the TLS sidecar), leaving every existing
      resource request and limit — including GPU asks — untouched.

    The ``mooncake-efa=true`` selector pins the pod to the dedicated
    ``mooncake-efa-pool`` NodePool, which only offers instance families with
    >=80GB of GPU memory and FP8-capable Hopper/Blackwell GPUs. This keeps role
    pods off the A100-40GB ``p4d`` family that the shared training EFA pool
    still offers — that family OOMs on many models and cannot run FP8 KV-cache
    configs, so Karpenter selecting it for a mooncake pod is a latent failure.

    When the transfer protocol is explicitly set to anything other than
    ``rdma`` (for example ``tcp``) the pod is left exactly as it was: no
    toleration, no node selector, and no device request are added. An unset
    protocol defaults to ``rdma`` — matching the rest of the Mooncake path — so
    a disaggregated endpoint lands on EFA by default.

    Tolerations, selectors, and device requests are applied idempotently, so
    re-running over an already-scheduled pod produces no duplicates.

    Args:
        mooncake: The ``spec["mooncake"]`` block; ``transfer.protocol``
            (defaulting to ``rdma`` when unset) decides whether EFA scheduling
            applies.
        pod_spec: The pod specification to mutate in place.
    """
    protocol, _device_name = _resolved_mooncake_transfer(mooncake)
    if protocol != "rdma":
        return

    # Tolerate the EFA taint without disturbing existing tolerations.
    tolerations = list(pod_spec.tolerations or [])
    if not any(t.key == EFA_RESOURCE_NAME for t in tolerations):
        tolerations.append(
            client.V1Toleration(
                key=EFA_RESOURCE_NAME,
                operator="Equal",
                value="true",
                effect="NoSchedule",
            )
        )
    pod_spec.tolerations = tolerations

    # Merge the EFA node selectors with any selectors already in place. The
    # generic efa=true selector lands the pod on EFA fabric; mooncake-efa=true
    # narrows that to the dedicated mooncake-efa-pool, which excludes the
    # A100-40GB p4d family that the shared training EFA pool still offers.
    node_selector = dict(pod_spec.node_selector or {})
    node_selector[EFA_NODE_SELECTOR_KEY] = EFA_NODE_SELECTOR_VALUE
    node_selector[MOONCAKE_EFA_NODE_SELECTOR_KEY] = MOONCAKE_EFA_NODE_SELECTOR_VALUE
    pod_spec.node_selector = node_selector

    # Request at least one EFA device, preserving existing requests and limits
    # (notably the GPU asks). Apply to containers that already request an
    # accelerator; if none do, apply to every workload container so the pod
    # still asks for the fabric it needs. The TLS sidecar only relays HTTPS over
    # loopback and never takes a device.
    containers = [
        container
        for container in pod_spec.containers or []
        if getattr(container, "name", None) != ENDPOINT_TLS_PROXY_CONTAINER
    ]
    accelerator_keys = ("nvidia.com/gpu", "aws.amazon.com/neuron")

    def _requests_accelerator(container: client.V1Container) -> bool:
        reqs = container.resources
        if reqs is None:
            return False
        for table in (reqs.requests, reqs.limits):
            if table and any(key in table for key in accelerator_keys):
                return True
        return False

    targets = [c for c in containers if _requests_accelerator(c)] or list(containers)
    for container in targets:
        if container.resources is None:
            container.resources = client.V1ResourceRequirements()
        if container.resources.requests is None:
            container.resources.requests = {}
        if container.resources.limits is None:
            container.resources.limits = {}
        container.resources.requests.setdefault(EFA_RESOURCE_NAME, "1")
        container.resources.limits.setdefault(EFA_RESOURCE_NAME, "1")


def _reject_bootstrap_window_collision(base_port: int) -> None:
    """Refuse a KV-transfer bootstrap window that contains the TLS sidecar port.

    Mooncake workers bind ``base_port + dp_rank * tp_size + tp_rank``, anywhere
    in the inclusive window the ``allow-rdma-bootstrap`` rule opens
    (``base_port`` through ``base_port + MOONCAKE_BOOTSTRAP_PORT_SPAN``). A
    worker landing on ENDPOINT_TLS_PORT would collide with the sidecar in the
    shared pod network namespace, so the render names the conflict instead.
    """
    if base_port <= ENDPOINT_TLS_PORT <= base_port + MOONCAKE_BOOTSTRAP_PORT_SPAN:
        lowest_clash = ENDPOINT_TLS_PORT - MOONCAKE_BOOTSTRAP_PORT_SPAN
        raise ValueError(
            f"mooncake.transfer.bootstrap_base_port {base_port} opens the KV-transfer "
            f"bootstrap window {base_port}-{base_port + MOONCAKE_BOOTSTRAP_PORT_SPAN}, which "
            f"contains port {ENDPOINT_TLS_PORT}, reserved for the model pod's TLS sidecar; "
            f"choose a base port outside {lowest_clash}-{ENDPOINT_TLS_PORT}"
        )
