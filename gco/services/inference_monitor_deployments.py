"""The Deployments that run an endpoint's model server.

Renders the model pod: the model container and its probes, the optional
``model-sync`` init container that copies the model from S3, accelerator
requests, scheduling, the TLS sidecar, and for Mooncake roles the mounted
transport configuration. Reads, creates, scales and re-images Deployments
under the endpoint's ownership checks.
"""

from functools import partial
from typing import Any

from kubernetes import client
from kubernetes.client.exceptions import ApiException
from kubernetes.client.models import V1Deployment

from gco.hyperpod_config import (
    CAPACITY_PROVIDER_HYPERPOD,
    CAPACITY_PROVIDER_LABEL,
    hyperpod_toleration,
)
from gco.k8s_objects import present
from gco.local_zones import LOCAL_ZONE_LABEL
from gco.models.inference_models import (
    GPU_NAME_NODE_LABEL,
    INFERENCE_PROBE_TIMEOUT_SECONDS,
    INSTANCE_TYPE_NODE_LABEL,
    SGLANG_UNSUPPORTED_GPU_NAMES,
)
from gco.services.inference_monitor_authority import ResourceAuthorityMixin
from gco.services.inference_monitor_base import (
    ForeignEndpointResourceError,
    ReconcileFencedError,
    logger,
)
from gco.services.inference_monitor_mooncake_config import (
    MOONCAKE_BOOTSTRAP_BASE_PORT,
    MOONCAKE_CONFIG_FILE_PATH,
    MOONCAKE_CONFIG_MOUNT_DIR,
    MOONCAKE_CONFIG_PATH_ENV,
    VLLM_MOONCAKE_BOOTSTRAP_PORT_ENV,
    _reject_bootstrap_window_collision,
)
from gco.services.inference_monitor_tls import (
    MODEL_POD_TERMINATION_GRACE_SECONDS,
    _endpoint_tls_pod_annotations,
    _reject_tls_port_collision,
    _tls_proxy_config_map_name,
    build_endpoint_tls_proxy,
)

# Official AWS CLI v2 multi-architecture image. Keep the readable release tag
# and immutable manifest-list digest together: both amd64 and arm64 inference
# nodes resolve through this single verified index.
AWS_CLI_IMAGE = (
    "public.ecr.aws/aws-cli/aws-cli:2.42.7@"
    "sha256:ada60c30ec4b9883051944b5bdc75a4cf3f7efd848b5e106a70bb4bdef373aa0"
)

# The inference namespace's EFS volume (the PVC 20-storage-efs.yaml creates)
# and where a model pod mounts it. ``model-sync`` copies an S3 model source
# into the endpoint's own directory under it (``_model_cache_dir``), which the
# cleanup Job of inference_monitor_cleanup removes once the endpoint is deleted.
MODEL_CACHE_CLAIM = "efs-claim"
MODEL_CACHE_MOUNT_DIR = "/models"


def _model_cache_dir(name: str) -> str:
    """The directory ``model-sync`` copies the S3 model source of the pods named ``name`` into.

    ``name`` is the endpoint name for its Deployment and Mooncake roles, and
    ``<endpoint>-canary`` for its canary.
    """
    return f"{MODEL_CACHE_MOUNT_DIR}/{name}"


def _vllm_args_name_model(args: list[str]) -> bool:
    """True when vLLM arguments already choose the model to serve.

    The model is named by ``--model`` / ``--model=...``, by the positional tag
    ``vllm serve`` takes first, or inside a ``--config`` file the operator owns.
    """
    tokens = [str(arg) for arg in args]
    if tokens and not tokens[0].startswith("-"):
        return True
    return any(
        token in ("--model", "--config") or token.startswith(("--model=", "--config="))
        for token in tokens
    )


def _model_server_command(
    spec: dict[str, Any],
    image: str,
    env_vars: dict[str, Any],
    port: Any,
    serving_prefix: str,
    extra_args: list[str] | None,
) -> tuple[str | None, Any, Any]:
    """Return the serving runtime and the model container's command and arguments.

    The runtime is the spec's ``framework``; for an endpoint without one it is
    detected from the image name. vLLM is given ``--model`` and
    ``--root-path``, SGLang its launcher, host, port and model path, each only
    where the spec's own arguments do not set it, and ``extra_args`` come
    last. Otherwise ``command`` and ``args`` are the spec's own values.
    """
    command = spec.get("command")
    args = spec.get("args")

    # Runtime behavior is persisted explicitly by callers that need a
    # strict adapter. Legacy endpoints without the field retain image
    # detection. Only vLLM is given --root-path: the authenticated platform
    # proxy strips /inference/{name} before forwarding /health, /generate
    # or /server_info to the model Service, so SGLang serves its documented
    # unprefixed paths.
    runtime_framework = spec.get("framework")
    if runtime_framework not in ("vllm", "sglang"):
        image_lower = image.lower()
        if "vllm" in image_lower:
            runtime_framework = "vllm"
        elif "sglang" in image_lower:
            runtime_framework = "sglang"
        else:
            runtime_framework = None
    if not command and runtime_framework == "vllm":
        # vLLM never reads MODEL itself, so without this a deploy with
        # -e MODEL=... served vLLM's built-in default model while
        # ``gco inference invoke`` asked for MODEL by name. The model goes
        # on argv as ``--model $(MODEL)`` (the kubelet expands it at
        # container start); ``--model`` rather than the positional tag
        # works for both the ``vllm serve`` and the older api_server
        # entrypoints. Operator arguments that already name a model win.
        args = list(args) if args else []
        if "MODEL" in env_vars and not _vllm_args_name_model(args):
            args = ["--model", "$(MODEL)", *args]
        if "--root-path" not in args:
            args = [*args, "--root-path", serving_prefix]
    if not command and runtime_framework == "sglang":
        # The lmsysorg/sglang image has no entrypoint (its CMD is a shell),
        # so the renderer supplies the official launcher. The launcher
        # binds 127.0.0.1:30000 by default, which the pod's Service could
        # never reach, so the host and the spec's port are pinned unless
        # the operator passed them explicitly. The model comes from
        # ``--model-path`` in the args when given; otherwise from the
        # ``MODEL`` environment convention every GCO renderer shares,
        # expanded by the kubelet at container start.
        command = ["python3", "-m", "sglang.launch_server"]
        args = list(args) if args else []
        if "--host" not in args:
            args.extend(["--host", "0.0.0.0"])  # container listener
        if "--port" not in args:
            args.extend(["--port", str(port)])
        if "--model-path" not in args and "--model" not in args and "MODEL" in env_vars:
            args.extend(["--model-path", "$(MODEL)"])

    # Append caller-supplied arguments (for example the rendered
    # --kv-transfer-config) after any root-path injection so they survive
    # alongside user --extra-args.
    if extra_args:
        args = (list(args) if args else []) + list(extra_args)
    return runtime_framework, command, args


def _model_container_resources(
    resources: dict[str, Any], accelerator: object, gpu_count: int
) -> client.V1ResourceRequirements:
    """Return the model container's requests and limits, accelerator devices included.

    ``resources`` is the spec's ``resources`` block. The GPU or Neuron devices
    are added to its ``requests`` and ``limits`` dicts when it sets them, and
    to the defaults otherwise.
    """
    resource_reqs = client.V1ResourceRequirements(
        requests=resources.get("requests", {"cpu": "1", "memory": "4Gi"}),
        limits=resources.get("limits", {"cpu": "4", "memory": "16Gi"}),
    )
    # Add accelerator resources (GPU or Neuron)
    if gpu_count > 0:
        if accelerator == "neuron":
            # AWS Trainium/Inferentia — request Neuron devices
            if resource_reqs.limits is None:
                resource_reqs.limits = {}
            resource_reqs.limits["aws.amazon.com/neuron"] = str(gpu_count)
            if resource_reqs.requests is None:
                resource_reqs.requests = {}
            resource_reqs.requests["aws.amazon.com/neuron"] = str(gpu_count)
        else:
            # NVIDIA GPU (default)
            if resource_reqs.limits is None:
                resource_reqs.limits = {}
            resource_reqs.limits["nvidia.com/gpu"] = str(gpu_count)
            if resource_reqs.requests is None:
                resource_reqs.requests = {}
            resource_reqs.requests["nvidia.com/gpu"] = str(gpu_count)
    return resource_reqs


def _model_pod_scheduling(
    spec: dict[str, Any], accelerator: object, gpu_count: int, runtime_framework: str | None
) -> tuple[list[client.V1Toleration], Any, client.V1Affinity | None]:
    """Return the model pod's tolerations, node selector and node affinity.

    The accelerator sets the toleration and the default node selector, the
    spec's ``capacity_type`` pins spot, on-demand or HyperPod capacity, SGLang
    pods stay off GPUs its kernels do not support, and ``gpu_type`` becomes a
    preferred instance type. ``allow_local_zones`` tolerates the Local Zone
    taint and prefers nodes outside Local Zones, so a pod goes to one only
    when the Region's Availability Zones cannot place it. The node selector is
    the spec's own ``node_selector`` dict when it sets one.
    """
    # Build tolerations based on accelerator type
    if accelerator == "neuron":
        tolerations = [
            client.V1Toleration(
                key="aws.amazon.com/neuron",
                operator="Equal",
                value="true",
                effect="NoSchedule",
            )
        ]
    else:
        tolerations = [
            client.V1Toleration(
                key="nvidia.com/gpu",
                operator="Equal",
                value="true",
                effect="NoSchedule",
            )
        ]

    # Node selector based on accelerator type. A HyperPod node carries
    # none of the EKS-managed GPU labels, so the default accelerator
    # selector would keep the pods off the very nodes they asked for.
    capacity_type = spec.get("capacity_type")
    node_selector = spec.get("node_selector", {})
    if gpu_count > 0 and not node_selector and capacity_type != CAPACITY_PROVIDER_HYPERPOD:
        if accelerator == "neuron":
            node_selector = {"accelerator": "neuron"}
        else:
            node_selector = {"eks.amazonaws.com/instance-gpu-manufacturer": "nvidia"}

    # Apply capacity type preference: spot / on-demand pin Karpenter's
    # label; hyperpod pins GCO's provider label and tolerates the taint
    # every HyperPod node carries (see gco/hyperpod_config.py).
    if capacity_type in ("spot", "on-demand"):
        node_selector["karpenter.sh/capacity-type"] = capacity_type
    elif capacity_type == CAPACITY_PROVIDER_HYPERPOD:
        node_selector[CAPACITY_PROVIDER_LABEL] = CAPACITY_PROVIDER_HYPERPOD
        hyperpod = hyperpod_toleration()
        tolerations.append(
            client.V1Toleration(
                key=hyperpod["key"],
                operator=hyperpod["operator"],
                value=hyperpod["value"],
                effect=hyperpod["effect"],
            )
        )

    # SGLang's prebuilt kernels need compute capability >= 8.0; the
    # shipped inference NodePool's cheapest fit is a T4 (g4dn), where the
    # server crash-loops with "no kernel image is available for execution
    # on the device". A required NotIn affinity keeps SGLang pods off
    # pre-Ampere GPUs while composing with any operator node selector
    # (a plain map cannot express "anything but"). Nodes without the
    # label are unaffected, so self-managed node groups keep working.
    affinity = None
    if runtime_framework == "sglang" and accelerator != "neuron" and gpu_count > 0:
        affinity = client.V1Affinity(
            node_affinity=client.V1NodeAffinity(
                required_during_scheduling_ignored_during_execution=client.V1NodeSelector(
                    node_selector_terms=[
                        client.V1NodeSelectorTerm(
                            match_expressions=[
                                client.V1NodeSelectorRequirement(
                                    key=GPU_NAME_NODE_LABEL,
                                    operator="NotIn",
                                    values=list(SGLANG_UNSUPPORTED_GPU_NAMES),
                                )
                            ]
                        )
                    ]
                )
            )
        )

    allow_local_zones = spec.get("allow_local_zones") is True
    if allow_local_zones:
        tolerations.append(
            client.V1Toleration(key=LOCAL_ZONE_LABEL, operator="Exists", effect="NoSchedule")
        )

    def outside_local_zones() -> client.V1NodeSelectorRequirement:
        return client.V1NodeSelectorRequirement(key=LOCAL_ZONE_LABEL, operator="DoesNotExist")

    # ``--gpu-type`` is a hint, so it is a preferred node affinity rather
    # than a selector: Karpenter first tries to launch exactly this
    # instance type and relaxes the preference when it can't, so a type
    # that is out of capacity, or excluded by a selector or the SGLang
    # affinity above, never leaves the pod unschedulable.
    preferred_type = spec.get("gpu_type")
    has_type = isinstance(preferred_type, str) and bool(preferred_type.strip())

    def of_type() -> client.V1NodeSelectorRequirement:
        return client.V1NodeSelectorRequirement(
            key=INSTANCE_TYPE_NODE_LABEL, operator="In", values=[str(preferred_type).strip()]
        )

    # Karpenter treats the heaviest preference as required and drops it only
    # when no NodePool can satisfy it, so with Local Zones allowed the terms
    # run: the preferred type in the Region, any type in the Region, then the
    # preferred type anywhere. kube-scheduler ranks existing nodes the same way.
    terms: list[tuple[int, list[client.V1NodeSelectorRequirement]]] = []
    if has_type and allow_local_zones:
        terms = [
            (100, [of_type(), outside_local_zones()]),
            (99, [outside_local_zones()]),
            (98, [of_type()]),
        ]
    elif has_type:
        terms = [(100, [of_type()])]
    elif allow_local_zones:
        terms = [(100, [outside_local_zones()])]
    if terms:
        if affinity is None:
            affinity = client.V1Affinity(node_affinity=client.V1NodeAffinity())
        node_affinity = present(affinity.node_affinity, "affinity.node_affinity")
        node_affinity.preferred_during_scheduling_ignored_during_execution = [
            client.V1PreferredSchedulingTerm(
                weight=weight,
                preference=client.V1NodeSelectorTerm(match_expressions=expressions),
            )
            for weight, expressions in terms
        ]
    return tolerations, node_selector, affinity


def _rolled_out_ready_replicas(deployment: Any) -> int:
    """Ready replicas known to run ``deployment``'s current pod template.

    ``readyReplicas`` also counts the previous template's pods while a rollout
    replaces them. Until the Deployment controller has observed the current
    generation every pod counts as old; after that the pods not yet updated
    (``replicas - updatedReplicas``) are subtracted as if all were Ready. The
    result is a lower bound, exact once the old pods are gone. The API omits
    zero counts, so a missing ``updatedReplicas`` is zero; a status without a
    ``replicas`` count has no pods to tell apart.
    """
    status = getattr(deployment, "status", None)
    ready = getattr(status, "ready_replicas", None)
    ready_count = ready if isinstance(ready, int) else 0
    generation = getattr(getattr(deployment, "metadata", None), "generation", None)
    observed = getattr(status, "observed_generation", None)
    if isinstance(generation, int) and not (isinstance(observed, int) and observed >= generation):
        return 0
    total = getattr(status, "replicas", None)
    if not isinstance(total, int):
        return ready_count
    updated = getattr(status, "updated_replicas", None)
    updated_count = updated if isinstance(updated, int) else 0
    return max(0, min(ready_count - (total - updated_count), updated_count))


def _pod_template_annotations(deployment: Any) -> dict[str, str]:
    """A copy of a live Deployment's pod-template annotations (empty when it has none)."""
    template = getattr(getattr(deployment, "spec", None), "template", None)
    annotations = getattr(getattr(template, "metadata", None), "annotations", None)
    return dict(annotations) if isinstance(annotations, dict) else {}


class DeploymentMixin(ResourceAuthorityMixin):
    """Renders model Deployments and reads, creates, scales and re-images them."""

    def _deployment_exists(self, name: str, namespace: str) -> bool:
        return self._get_deployment(name, namespace) is not None

    def _get_owned_deployment(self, name: str, namespace: str) -> V1Deployment | None:
        """:meth:`_get_deployment`, reading another endpoint's Deployment as absent."""
        try:
            return self._get_deployment(name, namespace)
        except ForeignEndpointResourceError:
            return None

    def _get_deployment(self, name: str, namespace: str) -> V1Deployment | None:
        try:
            deployment = self.apps_v1.read_namespaced_deployment(
                name, namespace, _request_timeout=self._k8s_timeout
            )
        except ApiException as error:
            if error.status == 404:
                return None
            raise
        # The resource it was given, or None once it has deleted it.
        authorized: V1Deployment | None = self._authorize_resource(
            deployment,
            kind="deployment",
            resource_name=name,
            patch_metadata=partial(
                self.apps_v1.patch_namespaced_deployment,
                name,
                namespace,
                _request_timeout=self._k8s_timeout,
            ),
            read_resource=lambda: self.apps_v1.read_namespaced_deployment(
                name, namespace, _request_timeout=self._k8s_timeout
            ),
            delete_resource=partial(
                self.apps_v1.delete_namespaced_deployment,
                name,
                namespace,
                _request_timeout=self._k8s_timeout,
            ),
        )

        return authorized

    def _get_deployment_image(self, deployment: V1Deployment) -> str | None:
        """Get the image of the first container in a deployment."""
        pod_spec = present(deployment.spec.template.spec, "deployment.spec.template.spec")
        containers = pod_spec.containers
        if containers:
            image: str | None = containers[0].image
            return image
        return None

    def _resolve_image_for_region(self, spec: dict[str, Any]) -> str:
        """Pick the image URI this region should pull from.

        ``cli.inference.InferenceManager.deploy`` populates
        ``spec["region_image_uris"]`` with a per-region map when the
        primary image is an ECR URI, so each cluster can pull from its
        local replica instead of crossing the WAN. The map is omitted
        for non-ECR refs and for deploys with ``rewrite_image=False``,
        in which case we fall back to the flat ``spec["image"]`` URI.

        When the map is present but lacks an entry for ``self.region``
        (a target region was added after the spec was last written),
        the flat URI is also used so the deployment doesn't break — the
        next reconcile after a fresh deploy picks up the right URI.
        """
        region_map = spec.get("region_image_uris")
        if isinstance(region_map, dict):
            uri = region_map.get(self.region)
            if isinstance(uri, str) and uri:
                return uri
        return str(spec["image"])

    def _create_deployment(
        self,
        name: str,
        namespace: str,
        spec: dict[str, Any],
        *,
        tls_proxy_config_map: str | None = None,
    ) -> None:
        """Create a Kubernetes Deployment for an inference endpoint.

        ``tls_proxy_config_map`` names the ConfigMap carrying the TLS sidecar
        program when it is not ``name``'s own: a canary Deployment shares its
        endpoint's ConfigMap.
        """
        replicas = spec.get("replicas", 1)
        deployment = self._build_inference_deployment_object(
            name=name,
            deploy_name=name,
            app_label=name,
            namespace=namespace,
            spec=spec,
            replicas=replicas,
            tls_proxy_config_map=tls_proxy_config_map,
        )
        self._assert_mutation_authority()
        self.apps_v1.create_namespaced_deployment(
            namespace, deployment, _request_timeout=self._k8s_timeout
        )
        self._confirm_created_resource(
            kind="deployment",
            resource_name=name,
            read_resource=partial(
                self.apps_v1.read_namespaced_deployment,
                name,
                namespace,
                _request_timeout=self._k8s_timeout,
            ),
            delete_resource=partial(
                self.apps_v1.delete_namespaced_deployment,
                name,
                namespace,
                _request_timeout=self._k8s_timeout,
            ),
        )
        logger.info("Created deployment %s/%s", namespace, name)

    def _build_inference_deployment_object(
        self,
        name: str,
        deploy_name: str,
        app_label: str,
        namespace: str,
        spec: dict[str, Any],
        replicas: int,
        extra_args: list[str] | None = None,
        extra_labels: dict[str, str] | None = None,
        *,
        tls_proxy_config_map: str | None = None,
    ) -> client.V1Deployment:
        """Build the ``V1Deployment`` object for an inference workload.

        Shared by the single-Deployment path and the role-split prefill/decode/
        store paths. ``name`` is the endpoint name (used for the in-cluster
        serving prefix and model cache directory), ``deploy_name`` is the
        Kubernetes object name, and ``app_label`` is the selector label that
        Services and autoscalers target. ``extra_args`` are appended to the
        container args (for example the rendered ``--kv-transfer-config``), and
        ``extra_labels`` are merged into both the Deployment and pod-template
        labels so role pods carry a stable role marker.

        The pod always carries the ``endpoint-tls-proxy`` sidecar after the
        model container, fronting the model's own port; its program comes from
        ``tls_proxy_config_map`` (default: ``name``'s ``{name}-tls-proxy``).
        """
        image = self._resolve_image_for_region(spec)
        port = spec.get("port", 8000)
        _reject_tls_port_collision(port)
        gpu_count = spec.get("gpu_count", 1)
        health_path = spec.get("health_check_path", "/health")
        env_vars = spec.get("env", {})
        # Stable block hashing across data-parallel ranks: identical prompts
        # must hash identically so shared prefix-cache hits are not lost
        # between pods. The disaggregated serving image (upstream vLLM) no
        # longer bakes this in, so default it here; an explicit spec env wins.
        env_vars = {"PYTHONHASHSEED": "0", **env_vars}
        resources = spec.get("resources", {})
        model_path = spec.get("model_path")

        # Build container
        container_env = [client.V1EnvVar(name=k, value=str(v)) for k, v in env_vars.items()]

        serving_prefix = f"/inference/{name}"
        runtime_framework, command, args = _model_server_command(
            spec, image, env_vars, port, serving_prefix, extra_args
        )

        accelerator = spec.get("accelerator", "nvidia")
        resource_reqs = _model_container_resources(resources, accelerator, gpu_count)

        volume_mounts = []
        volumes = []
        init_containers = []
        model_source = spec.get("model_source")

        if model_path or model_source:
            volume_mounts.append(
                client.V1VolumeMount(
                    name="model-storage",
                    mount_path=MODEL_CACHE_MOUNT_DIR,
                )
            )
            volumes.append(
                client.V1Volume(
                    name="model-storage",
                    persistent_volume_claim=client.V1PersistentVolumeClaimVolumeSource(
                        claim_name=MODEL_CACHE_CLAIM,
                    ),
                )
            )

        # Mooncake role pods read the shared transport config (metadata-server
        # address, protocol, device) from the per-endpoint ``{name}-mooncake``
        # ConfigMap mounted read-only at MOONCAKE_CONFIG_MOUNT_DIR, pointed at by
        # MOONCAKE_CONFIG_PATH, and learn the KV-transfer bootstrap base port via
        # VLLM_MOONCAKE_BOOTSTRAP_PORT. Plain (non-mooncake) endpoints are
        # untouched: no volume, mount, or env is added.
        mooncake_block = spec.get("mooncake")
        if mooncake_block:
            volume_mounts.append(
                client.V1VolumeMount(
                    name="mooncake-config",
                    mount_path=MOONCAKE_CONFIG_MOUNT_DIR,
                    read_only=True,
                )
            )
            volumes.append(
                client.V1Volume(
                    name="mooncake-config",
                    config_map=client.V1ConfigMapVolumeSource(name=f"{name}-mooncake"),
                )
            )
            transfer_block = mooncake_block.get("transfer") or {}
            base_port = transfer_block.get("bootstrap_base_port", MOONCAKE_BOOTSTRAP_BASE_PORT)
            try:
                base_port = int(base_port)
            except TypeError, ValueError:
                base_port = MOONCAKE_BOOTSTRAP_BASE_PORT
            _reject_bootstrap_window_collision(base_port)
            container_env.append(
                client.V1EnvVar(name=MOONCAKE_CONFIG_PATH_ENV, value=MOONCAKE_CONFIG_FILE_PATH)
            )
            container_env.append(
                client.V1EnvVar(name=VLLM_MOONCAKE_BOOTSTRAP_PORT_ENV, value=str(base_port))
            )

        # Sync directly with literal argv so a model URI can never become
        # shell syntax. ``aws s3 sync`` avoids retransferring unchanged
        # objects on reruns while also repairing partial downloads.
        if model_source and model_source.startswith("s3://"):
            model_dest = _model_cache_dir(name)
            init_containers.append(
                client.V1Container(
                    name="model-sync",
                    image=AWS_CLI_IMAGE,
                    command=["aws"],
                    args=["s3", "sync", model_source, model_dest, "--quiet"],
                    volume_mounts=[
                        client.V1VolumeMount(
                            name="model-storage",
                            mount_path=MODEL_CACHE_MOUNT_DIR,
                        )
                    ],
                    resources=client.V1ResourceRequirements(
                        requests={"cpu": "1", "memory": "2Gi"},
                        limits={"cpu": "4", "memory": "8Gi"},
                    ),
                )
            )

        # Probe path depends on whether the server handles the prefix
        uses_root_path = args is not None and "--root-path" in args
        probe_health = f"{serving_prefix}{health_path}" if uses_root_path else health_path

        # Every probe states its timeout; the kubelet's silent 1 s default is
        # what killed a healthy SGLang container every ~3 minutes (its /health
        # generates a token and polls at one-second steps, so it answers in
        # just over a second and never faster). See INFERENCE_PROBE_TIMEOUT_SECONDS.
        probe_timeout = INFERENCE_PROBE_TIMEOUT_SECONDS

        container = client.V1Container(
            name="inference",
            image=image,
            ports=[client.V1ContainerPort(container_port=port)],
            env=container_env if container_env else None,
            resources=resource_reqs,
            volume_mounts=volume_mounts if volume_mounts else None,
            command=command,
            args=args,
            # A model server answers its health path only once the weights are
            # downloaded and loaded: SGLang returns 503 until then, and vLLM
            # and Triton don't listen at all. For a multi-gigabyte checkpoint
            # that outlasts the liveness budget below (about three minutes),
            # and every restart downloads the weights again, so the pod never
            # comes up. The startup probe holds liveness off for up to 20
            # minutes while that happens, whatever the runtime.
            startup_probe=client.V1Probe(
                http_get=client.V1HTTPGetAction(path=probe_health, port=port),
                period_seconds=15,
                failure_threshold=80,
                timeout_seconds=probe_timeout,
            ),
            liveness_probe=client.V1Probe(
                http_get=client.V1HTTPGetAction(path=probe_health, port=port),
                initial_delay_seconds=120,
                period_seconds=15,
                failure_threshold=5,
                timeout_seconds=probe_timeout,
            ),
            readiness_probe=client.V1Probe(
                http_get=client.V1HTTPGetAction(path=probe_health, port=port),
                initial_delay_seconds=30,
                period_seconds=10,
                timeout_seconds=probe_timeout,
            ),
        )

        tolerations, node_selector, affinity = _model_pod_scheduling(
            spec, accelerator, gpu_count, runtime_framework
        )

        labels = {
            "app": app_label,
            "project": "gco",
            "gco.io/type": "inference",
        }
        if extra_labels:
            labels.update(extra_labels)

        # The model container stays first: image reconciliation and every
        # consumer that reads ``containers[0]`` address the model server.
        sidecar = build_endpoint_tls_proxy(
            port, tls_proxy_config_map or _tls_proxy_config_map_name(name)
        )

        deployment = client.V1Deployment(
            metadata=client.V1ObjectMeta(
                name=deploy_name,
                namespace=namespace,
                labels=self._owned_labels(labels),
                annotations=self._provenance_annotations(),
            ),
            spec=client.V1DeploymentSpec(
                replicas=replicas,
                selector=client.V1LabelSelector(
                    match_labels={"app": app_label},
                ),
                template=client.V1PodTemplateSpec(
                    metadata=client.V1ObjectMeta(
                        labels=dict(labels),
                        annotations=_endpoint_tls_pod_annotations(
                            self._provenance_annotations(), sidecar
                        ),
                    ),
                    spec=client.V1PodSpec(
                        service_account_name="gco-service-account",
                        automount_service_account_token=False,
                        termination_grace_period_seconds=MODEL_POD_TERMINATION_GRACE_SECONDS,
                        containers=[container, sidecar.container],
                        init_containers=init_containers if init_containers else None,
                        tolerations=tolerations,
                        node_selector=node_selector if node_selector else None,
                        affinity=affinity,
                        volumes=[*volumes, *sidecar.volumes],
                    ),
                ),
            ),
        )

        return deployment

    def _scale_deployment(self, name: str, namespace: str, replicas: int) -> None:
        """Scale only the exact authorized Deployment resourceVersion."""
        deployment = self._get_deployment(name, namespace)
        if deployment is None:
            raise ReconcileFencedError(f"deployment {name} disappeared before scaling")
        _metadata, _annotations, _uid, resource_version = self._object_metadata(deployment)
        self._assert_mutation_authority()
        body: dict[str, Any] = {"spec": {"replicas": replicas}}
        if resource_version:
            body["metadata"] = {"resourceVersion": resource_version}
        self.apps_v1.patch_namespaced_deployment(
            name,
            namespace,
            body=body,
            _request_timeout=self._k8s_timeout,
        )

    def _update_deployment_image(self, name: str, namespace: str, image: str) -> None:
        """Update only the exact authorized Deployment resourceVersion."""
        deployment = self._get_deployment(name, namespace)
        if deployment is None:
            raise ReconcileFencedError(f"deployment {name} disappeared before image update")
        _metadata, _annotations, _uid, resource_version = self._object_metadata(deployment)
        self._assert_mutation_authority()
        body: dict[str, Any] = {
            "spec": {"template": {"spec": {"containers": [{"name": "inference", "image": image}]}}}
        }
        if resource_version:
            body["metadata"] = {"resourceVersion": resource_version}
        self.apps_v1.patch_namespaced_deployment(
            name,
            namespace,
            body=body,
            _request_timeout=self._k8s_timeout,
        )
