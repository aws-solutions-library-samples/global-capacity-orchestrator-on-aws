"""Inference endpoint commands."""

import codecs
import json
import sys
from email.message import Message
from typing import Any

import click

from ..config import GCOConfig
from ..errors import GCOError
from ..output import (
    confirm,
    emit_structured_document,
    get_output_formatter,
    interactive_echo,
)

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)


@click.group()
@pass_config
def inference(config: Any) -> None:
    """Manage multi-region inference endpoints.

    Endpoints live in the <project_name>-inference-endpoints DynamoDB table
    in the global Region of the deployment the CLI configuration names: the
    project_name and deployment_regions.global of cdk.json (or the config
    file, GCO_PROJECT_NAME and GCO_GLOBAL_REGION).
    """


#: Metric types --autoscale-metric accepts: cpu and memory scale through the
#: native HPA, gpu and gpu_memory on CloudWatch GPU utilization through KEDA.
_AUTOSCALE_METRIC_TYPES = ("cpu", "memory", "gpu", "gpu_memory")
_DEFAULT_AUTOSCALE_TARGET = 70
_DEFAULT_MIN_REPLICAS = 1
_DEFAULT_MAX_REPLICAS = 10

#: Why each deprecated Mooncake store setting changes nothing on the pods. At
#: vLLM v0.34.0 (Mooncake 0.3.14) the store vLLM embeds in each role pod has no
#: S3 tier and is set up without offload, and GCO renders neither setting.
_DEPRECATED_STORE_SETTINGS = {
    "--mooncake-cold-tier": "store.cold_tier_enabled",
    "--cold-tier": "store.cold_tier_enabled",
    "--no-cold-tier": "store.cold_tier_enabled",
    "--offload": "store.offload",
}

#: The ``gco inference populate-kv`` deprecation warning.
_POPULATE_KV_DEPRECATION = (
    "gco inference populate-kv is deprecated and will be removed in the next major "
    "release: nothing reads the objects it uploads, because the pods' Mooncake store "
    "has no S3 tier and an uploaded object is never a cache entry. Delete them, and "
    "their noncurrent versions, when you no longer need them (docs/INFERENCE.md)."
)


def _deprecated_store_setting(flag: str) -> str:
    """The deprecation warning for a Mooncake store flag that changes nothing on the pods."""
    reason = (
        "the pods' Mooncake store has no S3 tier"
        if "cold-tier" in flag
        else "vLLM sets up the pods' Mooncake store without offload"
    )
    return (
        f"{flag} is deprecated and will be removed in the next major release: it is "
        f"recorded in the endpoint spec ({_DEPRECATED_STORE_SETTINGS[flag]}) and has no "
        f"effect on the pods, because {reason}."
    )


def _key_value_options(
    ctx: click.Context, param: click.Parameter, values: tuple[str, ...]
) -> dict[str, str]:
    """Parse a repeatable KEY=VALUE option, refusing a value without '=' or a key."""
    pairs: dict[str, str] = {}
    for value in values:
        key, separator, item = value.partition("=")
        if not separator or not key:
            raise click.BadParameter(f"{value!r} is not KEY=VALUE", ctx=ctx, param=param)
        pairs[key] = item
    return pairs


def _autoscale_metrics(
    ctx: click.Context, param: click.Parameter, values: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Parse repeatable --autoscale-metric TYPE[:TARGET] values into {type, target} entries."""
    metrics: list[dict[str, Any]] = []
    for value in values:
        metric_type, separator, target = value.partition(":")
        if metric_type not in _AUTOSCALE_METRIC_TYPES:
            raise click.BadParameter(
                f"{value!r}: TYPE must be one of {', '.join(_AUTOSCALE_METRIC_TYPES)}",
                ctx=ctx,
                param=param,
            )
        if not separator:
            metrics.append({"type": metric_type, "target": _DEFAULT_AUTOSCALE_TARGET})
            continue
        if not (target.isascii() and target.isdigit()) or int(target) < 1:
            raise click.BadParameter(
                f"{value!r}: TARGET must be a whole-number utilization percentage of at "
                f"least 1, for example {metric_type}:{_DEFAULT_AUTOSCALE_TARGET}",
                ctx=ctx,
                param=param,
            )
        metrics.append({"type": metric_type, "target": int(target)})
    return metrics


@inference.command("deploy")
@click.argument("endpoint_name")
@click.option(
    "--image",
    "-i",
    default=None,
    help="Container image (e.g. vllm/vllm-openai:v0.34.0). Optional with "
    "--mooncake-mode: falls back to the default upstream Mooncake-enabled vLLM image.",
)
@click.option(
    "--framework",
    type=click.Choice(["vllm", "sglang"]),
    default=None,
    help="Explicit serving runtime contract; persisted for renderer/probe behavior. "
    "'sglang' renders the official launcher (python3 -m sglang.launch_server) "
    "listening on --port, with --model-path taken from -e MODEL=... unless passed "
    "via --extra-args, and needs an NVIDIA GPU of compute capability 8.0+ "
    "(A10G/L4/L40S/A100/H100): its pods are kept off T4 (g4dn) and older GPUs.",
)
@click.option(
    "--region",
    "-r",
    multiple=True,
    help="Target region(s). Repeatable. Default: all deployed regions",
)
@click.option("--replicas", default=1, help="Replicas per region (default: 1)")
@click.option("--gpu-count", default=1, help="GPUs per replica (default: 1)")
@click.option(
    "--gpu-type",
    help="Preferred instance type (e.g. g5.xlarge), rendered as a preferred node affinity on "
    "node.kubernetes.io/instance-type. A hint, not a requirement: the pods prefer it, and "
    "Karpenter launches another type when it can't get this one.",
)
@click.option(
    "--port",
    default=8000,
    help="Container port (default: 8000; SGLang's documented default is 30000). 8443 is "
    "refused: it is reserved for the pod's TLS sidecar, the only port the endpoint's "
    "Service publishes.",
)
@click.option(
    "--model-path",
    help="Mount the inference namespace's EFS volume (efs-claim, separate from the "
    "gco-shared-storage volume jobs use) at /models without syncing anything "
    "(--model-source mounts it too); point -e MODEL at a path under it.",
)
@click.option(
    "--model-source",
    help="S3 URI for model weights in the GCO model bucket (e.g. $(gco models uri "
    "llama3)), synced to /models/<endpoint name> in each region by an init container "
    "running as gco-service-account. Pods can read no other bucket outside the two "
    "shared buckets. Deleting the endpoint removes that directory.",
)
@click.option("--health-path", default="/health", help="Health check path (default: /health)")
@click.option(
    "--env",
    "-e",
    multiple=True,
    callback=_key_value_options,
    help="Environment variable (KEY=VALUE; refused without = or a key). Repeatable",
)
@click.option("--namespace", "-n", default="gco-inference", help="Kubernetes namespace")
@click.option(
    "--label",
    "-l",
    multiple=True,
    callback=_key_value_options,
    help="Label (key=value; refused without = or a key). Repeatable",
)
@click.option(
    "--min-replicas",
    type=click.IntRange(min=1),
    default=None,
    help=f"Autoscaling: minimum replicas (default: {_DEFAULT_MIN_REPLICAS}). "
    "Requires --autoscale-metric.",
)
@click.option(
    "--max-replicas",
    type=click.IntRange(min=1),
    default=None,
    help=f"Autoscaling: maximum replicas, at least --min-replicas (default: "
    f"{_DEFAULT_MAX_REPLICAS}). Requires --autoscale-metric.",
)
@click.option(
    "--autoscale-metric",
    multiple=True,
    callback=_autoscale_metrics,
    help="Autoscaling metric as TYPE[:TARGET] (cpu:70, memory:80, gpu:60). "
    "Repeatable. Enables autoscaling. TYPE is cpu, memory, gpu or gpu_memory; "
    f"TARGET is a whole-number utilization percentage (default: {_DEFAULT_AUTOSCALE_TARGET}). "
    "CPU/memory scale via the native HPA; gpu (and gpu_memory) scale on "
    "CloudWatch GPU utilization via KEDA.",
)
@click.option(
    "--capacity-type",
    type=click.Choice(["on-demand", "spot", "hyperpod"]),
    default=None,
    help=(
        "Pin the endpoint's pods to one node capacity type. Unset (the default) adds no "
        "selector: a new node is Spot when Spot is available and On-Demand otherwise, and a "
        "pod may land on any existing node with room. 'spot' pins to Spot with no fallback "
        "(pods stay Pending while Spot is unavailable). 'on-demand' pins to On-Demand; use it "
        "for production and single-replica endpoints. 'hyperpod' pins to the Region's "
        "SageMaker HyperPod nodes (cdk.json hyperpod; pods stay Pending without them)."
    ),
)
@click.option(
    "--allow-local-zones",
    is_flag=True,
    help=(
        "Let the model pods run in each target Region's AWS Local Zones (cdk.json "
        "local_zones) when its Availability Zones cannot place them. Requests still enter "
        "through the Region, so a pod in a Local Zone adds a network hop to each request. "
        "See docs/LOCAL_ZONES.md"
    ),
)
@click.option(
    "--extra-args",
    multiple=True,
    help="Extra arguments passed to the container, one argument per value (e.g. "
    "--extra-args=--max-model-len --extra-args 4096). Repeatable.",
)
@click.option(
    "--accelerator",
    type=click.Choice(["nvidia", "neuron"]),
    default="nvidia",
    help="Accelerator type: 'nvidia' for GPU instances (default), 'neuron' for Trainium/Inferentia.",
)
@click.option(
    "--node-selector",
    multiple=True,
    callback=_key_value_options,
    help="Node selector (key=value; refused without = or a key). Repeatable. "
    "E.g. --node-selector eks.amazonaws.com/instance-family=inf2",
)
@click.option(
    "--no-rewrite-image",
    is_flag=True,
    default=False,
    help="Skip the per-region ECR URI rewrite. The image URI is sent verbatim "
    "to every target region (operator owns cross-region pulls).",
)
@click.option(
    "--mooncake-mode",
    type=click.Choice(["disaggregated", "store", "both"]),
    default=None,
    help="Enable Mooncake serving: 'disaggregated' splits prefill/decode, "
    "'store' runs a shared KV-cache store, 'both' composes the two. When set "
    "and -i is omitted, the default upstream Mooncake-enabled vLLM image is used.",
)
@click.option(
    "--prefill-replicas",
    type=int,
    default=1,
    help="Prefill instance count (X in an XpYd topology) for the split modes, "
    "--mooncake-mode disaggregated or both.",
)
@click.option(
    "--decode-replicas",
    type=int,
    default=1,
    help="Decode instance count (Y in an XpYd topology) for the split modes, "
    "--mooncake-mode disaggregated or both.",
)
@click.option(
    "--mooncake-protocol",
    type=click.Choice(["rdma", "tcp"]),
    default=None,
    help="Mooncake transfer intent. 'rdma' (the default) schedules role pods "
    "on EFA and configures vLLM's connector protocol as 'efa'; 'tcp' is the "
    "non-EFA fallback. Requires --mooncake-mode.",
)
@click.option(
    "--mooncake-device-name",
    default=None,
    help="Network device passed to Mooncake (for example efa_0 or eth0). "
    "Omit or pass an empty value for auto-detection. Requires --mooncake-mode.",
)
@click.option(
    "--mooncake-autoscale",
    multiple=True,
    help="Per-role Mooncake autoscaling as ROLE:MIN:MAX[:METRIC:TARGET ...], "
    "e.g. 'prefill:1:8' or 'decode:2:16:cpu:70:gpu:60'. Repeatable (one per "
    "role); append additional METRIC:TARGET pairs to scale a role on multiple "
    "metrics (cpu/memory via HPA, gpu/gpu_memory via KEDA CloudWatch). Requires "
    "--mooncake-mode disaggregated|both; populates spec.mooncake.autoscaling "
    "(distinct from the legacy --autoscale-metric/--min-replicas flags).",
)
@click.option(
    "--mooncake-cold-tier",
    is_flag=True,
    default=False,
    help="Deprecated, no effect on the pods; removed in the next major release. "
    "Records store.cold_tier_enabled in the spec, but the pods' Mooncake store "
    "has no S3 tier. Requires --mooncake-mode store or both.",
)
@click.option(
    "--mooncake-proxy-image",
    default=None,
    help="Container image for the prefill-decode proxy (disaggregated/both). "
    "Defaults to the endpoint image, which bundles the reference proxy.",
)
@click.option(
    "--mooncake-admin-key-secret",
    default=None,
    help="Name of an existing Kubernetes Secret holding the prefill-decode "
    "proxy ADMIN_API_KEY. Optional: when omitted, each region's monitor "
    "auto-provisions a {name}-admin Secret with a generated key.",
)
@pass_config
def inference_deploy(  # noqa: C901 - predates the complexity limit
    config: Any,
    endpoint_name: Any,
    image: Any,
    framework: Any,
    region: Any,
    replicas: Any,
    gpu_count: Any,
    gpu_type: Any,
    port: Any,
    model_path: Any,
    model_source: Any,
    health_path: Any,
    env: Any,
    namespace: Any,
    label: Any,
    min_replicas: Any,
    max_replicas: Any,
    autoscale_metric: Any,
    capacity_type: Any,
    allow_local_zones: Any,
    extra_args: Any,
    accelerator: Any,
    node_selector: Any,
    no_rewrite_image: Any,
    mooncake_mode: Any,
    prefill_replicas: Any,
    decode_replicas: Any,
    mooncake_protocol: Any,
    mooncake_device_name: Any,
    mooncake_autoscale: Any,
    mooncake_cold_tier: Any,
    mooncake_proxy_image: Any,
    mooncake_admin_key_secret: Any,
) -> None:
    """Deploy an inference endpoint to one or more regions.

    The endpoint is registered in DynamoDB and the inference_monitor
    in each target region creates the Kubernetes resources automatically.

    ENDPOINT_NAME is a DNS-1035 label (lowercase letters, digits and '-',
    starting with a letter) of at most 55 characters. Its Kubernetes objects
    are named after it (NAME-canary, NAME-prefill, NAME-decode, NAME-proxy and
    others), so a name that overlaps another endpoint's object names, such as
    llama-canary beside llama, is refused.

    \b
    Examples:
        gco inference deploy my-llm -i vllm/vllm-openai:v0.34.0

    \b
        gco inference deploy qwen \\
            -i vllm/vllm-openai:v0.34.0 \\
            -e MODEL=Qwen/Qwen2.5-1.5B-Instruct \\
            --extra-args=--max-model-len --extra-args 4096

    \b
        gco inference deploy llama3-70b \\
            -i vllm/vllm-openai:v0.34.0 \\
            -r us-east-1 -r eu-west-1 \\
            --replicas 2 --gpu-count 4 \\
            --model-source $(gco models uri llama3-70b) \\
            -e MODEL=/models/llama3-70b

    vLLM is started with --model $(MODEL) unless --extra-args already name
    the model; each --extra-args value is one server argument.
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    # -e, -l and --node-selector arrive as KEY=VALUE maps, and each
    # --autoscale-metric as a {type, target} entry (see their callbacks).
    env_dict, labels_dict, node_selector_dict = env, label, node_selector

    # Replica bounds only bound autoscaling, which a metric enables; on their
    # own they would be dropped, so they are refused instead.
    autoscaling_config = None
    if autoscale_metric:
        min_bound = _DEFAULT_MIN_REPLICAS if min_replicas is None else min_replicas
        max_bound = _DEFAULT_MAX_REPLICAS if max_replicas is None else max_replicas
        if max_bound < min_bound:
            default_note = ", the default" if max_replicas is None else ""
            raise click.UsageError(
                f"--max-replicas ({max_bound}{default_note}) must be at least "
                f"--min-replicas ({min_bound})"
            )
        autoscaling_config = {
            "enabled": True,
            "min_replicas": min_bound,
            "max_replicas": max_bound,
            "metrics": autoscale_metric,
        }
    elif min_replicas is not None or max_replicas is not None:
        raise click.UsageError(
            "--min-replicas and --max-replicas bound autoscaling, which --autoscale-metric "
            "enables (for example --autoscale-metric cpu:70); for a fixed replica count "
            "use --replicas"
        )

    # Transfer overrides are meaningful only when a Mooncake block is being
    # authored. With no override, the monitor resolves the default RDMA intent
    # to vLLM's explicit EFA connector protocol and auto-detects the device.
    if (mooncake_protocol is not None or mooncake_device_name is not None) and not mooncake_mode:
        raise GCOError("--mooncake-protocol and --mooncake-device-name require --mooncake-mode.")

    mooncake_transfer_config: dict[str, Any] | None = None
    if mooncake_protocol is not None or mooncake_device_name is not None:
        mooncake_transfer_config = {}
        if mooncake_protocol is not None:
            mooncake_transfer_config["protocol"] = mooncake_protocol
        if mooncake_device_name is not None:
            mooncake_transfer_config["device_name"] = mooncake_device_name

    # Build per-role Mooncake autoscaling config (spec.mooncake.autoscaling).
    # This is distinct from the legacy single-Deployment autoscaling above:
    # each ROLE:MIN:MAX token sets a role's bounds, and any number of trailing
    # METRIC:TARGET pairs add scaling signals for that role. Bounds and metrics
    # are validated fail-fast in the deploy path before anything is persisted.
    mooncake_autoscaling_config: dict[str, Any] | None = None
    if mooncake_autoscale:
        if not mooncake_mode:
            raise GCOError("--mooncake-autoscale requires --mooncake-mode (disaggregated or both).")
        mooncake_autoscaling_config = {"enabled": True}
        for entry in mooncake_autoscale:
            parts = entry.split(":")
            # ROLE:MIN:MAX, then zero or more METRIC:TARGET pairs.
            if len(parts) < 3 or (len(parts) - 3) % 2 != 0:
                raise GCOError(
                    f"Invalid --mooncake-autoscale value '{entry}'. Expected "
                    "ROLE:MIN:MAX optionally followed by METRIC:TARGET pairs."
                )
            role = parts[0]
            if role not in ("prefill", "decode"):
                raise GCOError(
                    f"Invalid --mooncake-autoscale role '{role}'. Expected 'prefill' or 'decode'."
                )
            try:
                role_block: dict[str, Any] = {
                    "min_replicas": int(parts[1]),
                    "max_replicas": int(parts[2]),
                }
                metric_tokens = parts[3:]
                metrics = [
                    {"type": metric_tokens[i], "target": int(metric_tokens[i + 1])}
                    for i in range(0, len(metric_tokens), 2)
                ]
                if metrics:
                    role_block["metrics"] = metrics
            except ValueError as exc:
                raise GCOError(
                    f"Invalid --mooncake-autoscale numbers in '{entry}'. MIN, MAX, "
                    "and each TARGET must be integers."
                ) from exc
            mooncake_autoscaling_config[role] = role_block

    # --mooncake-cold-tier is deprecated: it is still accepted for store/both
    # modes and recorded in the spec, so scripts and stored specs keep working,
    # but nothing renders it.
    if mooncake_cold_tier and mooncake_mode not in ("store", "both"):
        raise GCOError(
            "--mooncake-cold-tier requires --mooncake-mode store or both "
            "(the cold tier extends the shared KV-cache store)."
        )

    mooncake_store_config: dict[str, Any] | None = None
    if mooncake_cold_tier:
        formatter.print_warning(_deprecated_store_setting("--mooncake-cold-tier"))
        mooncake_store_config = {"enabled": True, "cold_tier_enabled": True}

    # Configure the prefill-decode proxy that fronts split modes: an explicit
    # image (otherwise it defaults to the endpoint image) and the name of the
    # Kubernetes Secret holding its ADMIN_API_KEY.
    mooncake_proxy_config: dict[str, Any] | None = None
    if mooncake_proxy_image or mooncake_admin_key_secret:
        mooncake_proxy_config = {}
        if mooncake_proxy_image:
            mooncake_proxy_config["image"] = mooncake_proxy_image
        if mooncake_admin_key_secret:
            mooncake_proxy_config["admin_api_key_secret"] = mooncake_admin_key_secret

    # When no admin-key Secret is named, each region's monitor auto-provisions a
    # {name}-admin Secret with a generated key, so no manual step is needed.
    if mooncake_mode in ("disaggregated", "both") and not mooncake_admin_key_secret:
        formatter.print_info(
            "No --mooncake-admin-key-secret given; each region's inference "
            "monitor will auto-provision a '{name}-admin' Secret with a "
            "generated ADMIN_API_KEY. Pass --mooncake-admin-key-secret to use "
            "your own Secret instead."
        )

    try:
        manager = get_inference_manager(config)
        result = manager.deploy(
            endpoint_name=endpoint_name,
            image=image,
            framework=framework,
            target_regions=list(region) if region else None,
            replicas=replicas,
            gpu_count=gpu_count,
            gpu_type=gpu_type,
            port=port,
            model_path=model_path,
            model_source=model_source,
            health_check_path=health_path,
            env=env_dict or None,
            namespace=namespace,
            labels=labels_dict or None,
            autoscaling=autoscaling_config,
            capacity_type=capacity_type,
            allow_local_zones=allow_local_zones,
            extra_args=list(extra_args) if extra_args else None,
            accelerator=accelerator,
            node_selector=node_selector_dict or None,
            rewrite_image=not no_rewrite_image,
            mooncake_mode=mooncake_mode,
            prefill_replicas=prefill_replicas,
            decode_replicas=decode_replicas,
            mooncake_store=mooncake_store_config,
            mooncake_transfer=mooncake_transfer_config,
            mooncake_proxy=mooncake_proxy_config,
            mooncake_autoscaling=mooncake_autoscaling_config,
        )

        formatter.print_success(f"Endpoint '{endpoint_name}' registered for deployment")
        regions_str = ", ".join(result.get("target_regions", []))
        formatter.print_info(f"Target regions: {regions_str}")
        formatter.print_info(f"Ingress path: {result.get('ingress_path', '')}")
        formatter.print_info(
            "The inference_monitor in each region will create the resources. "
            "Use 'gco inference status' to track progress."
        )

        # Warn if deploying to a subset of regions. The endpoint is already
        # registered by now, so a failed lookup here is only a missing
        # warning: reporting "Failed to deploy endpoint" and exiting 1 would
        # misstate a deploy that succeeded.
        if region:
            from ..aws_client import get_aws_client as _get_client

            try:
                all_stacks = _get_client(config).discover_regional_stacks()
            except Exception as lookup_error:
                formatter.print_warning(
                    "Could not list the other deployed Regions to compare with -r "
                    f"({lookup_error}); the endpoint is registered for: {regions_str}."
                )
            else:
                all_regions = set(all_stacks.keys())
                target_set = set(result.get("target_regions", []))
                missing = all_regions - target_set
                if missing:
                    formatter.print_warning(
                        f"Endpoint is NOT deployed to: {', '.join(sorted(missing))}. "
                        "Global Accelerator may route users to those regions where "
                        "the endpoint won't exist. Consider deploying to all regions "
                        "(omit -r) for consistent global routing."
                    )

        if config.output_format != "table":
            formatter.print(result)

    except ValueError as e:
        raise GCOError(str(e)) from e
    except Exception as e:
        raise GCOError(f"Failed to deploy endpoint: {e}") from e


@inference.command("list")
@click.option("--state", "-s", help="Filter by state (deploying, running, stopped, deleted)")
@click.option("--region", "-r", help="Filter by target region")
@pass_config
def inference_list(config: Any, state: Any, region: Any) -> None:
    """List inference endpoints.

    \b
    Examples:
        gco inference list
        gco inference list --state running
        gco inference list -r us-east-1
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        endpoints = manager.list_endpoints(desired_state=state, region=region)

        if config.output_format != "table":
            formatter.print(endpoints)
            return

        if not endpoints:
            formatter.print_info("No inference endpoints found")
            return

        print(f"\n  Inference Endpoints ({len(endpoints)} found)")
        print("  " + "-" * 85)
        print(f"  {'NAME':<25} {'STATE':<12} {'REGIONS':<25} {'REPLICAS':>8} {'IMAGE'}")
        print("  " + "-" * 85)
        for ep in endpoints:
            name = ep.get("endpoint_name", "")[:24]
            ep_state = ep.get("desired_state", "unknown")
            regions = ", ".join(ep.get("target_regions", []))[:24]
            spec = ep.get("spec", {})
            replicas = spec.get("replicas", 1) if isinstance(spec, dict) else 1
            image = spec.get("image", "")[:40] if isinstance(spec, dict) else ""
            print(f"  {name:<25} {ep_state:<12} {regions:<25} {replicas:>8} {image}")

        print()

    except Exception as e:
        raise GCOError(f"Failed to list endpoints: {e}") from e


@inference.command("status")
@click.argument("endpoint_name")
@pass_config
def inference_status(config: Any, endpoint_name: Any) -> None:
    """Show detailed status of an inference endpoint.

    \b
    Examples:
        gco inference status my-llm
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        endpoint = manager.get_endpoint(endpoint_name)

        if not endpoint:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

        if config.output_format != "table":
            formatter.print(endpoint)
            return

        spec = endpoint.get("spec", {})
        print(f"\n  Endpoint: {endpoint_name}")
        print("  " + "-" * 60)
        print(f"  State:     {endpoint.get('desired_state', 'unknown')}")
        print(f"  Image:     {spec.get('image', 'N/A')}")
        print(f"  Replicas:  {spec.get('replicas', 1)}")
        print(f"  GPUs:      {spec.get('gpu_count', 0)}")
        print(f"  Port:      {spec.get('port', 8000)}")
        print(f"  Path:      {endpoint.get('ingress_path', 'N/A')}")
        print(f"  Namespace: {endpoint.get('namespace', 'N/A')}")
        print(f"  Created:   {endpoint.get('created_at', 'N/A')}")

        # Region status
        region_status = endpoint.get("region_status", {})
        if region_status:
            print("\n  Region Status:")
            print(f"  {'REGION':<18} {'STATE':<12} {'READY':>5} {'DESIRED':>7} {'LAST SYNC'}")
            print("  " + "-" * 65)
            for r, status in region_status.items():
                if isinstance(status, dict):
                    r_state = status.get("state", "unknown")
                    ready = status.get("replicas_ready", 0)
                    desired = status.get("replicas_desired", 0)
                    last_sync = status.get("last_sync", "N/A")
                    if last_sync and len(last_sync) > 19:
                        last_sync = last_sync[:19]
                    print(f"  {r:<18} {r_state:<12} {ready:>5} {desired:>7} {last_sync}")
        else:
            target_regions = endpoint.get("target_regions", [])
            print(f"\n  Target regions: {', '.join(target_regions)}")
            print("  (Waiting for inference_monitor to sync)")

        print()

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to get endpoint status: {e}") from e


@inference.command("scale")
@click.argument("endpoint_name")
@click.option("--replicas", "-r", required=True, type=int, help="New replica count")
@pass_config
def inference_scale(config: Any, endpoint_name: Any, replicas: Any) -> None:
    """Scale an inference endpoint.

    \b
    Examples:
        gco inference scale my-llm --replicas 4
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        result = manager.scale(endpoint_name, replicas)

        if result:
            formatter.print_success(f"Endpoint '{endpoint_name}' scaled to {replicas} replicas")
            _print_record(config, formatter, result)
        else:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to scale endpoint: {e}") from e


@inference.command("stop")
@click.argument("endpoint_name")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def inference_stop(config: Any, endpoint_name: Any, yes: Any) -> None:
    """Stop an inference endpoint (scale to zero, keep config).

    Every Deployment of the endpoint scales to zero, its canary included.
    Spec changes made while it is stopped (update-image, set-topology,
    configure-store, canary, promote, rollback) are kept and take effect when
    it starts.

    \b
    Examples:
        gco inference stop my-llm -y
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    if not yes:
        confirm(f"Stop endpoint '{endpoint_name}'?", abort=True)

    try:
        manager = get_inference_manager(config)
        result = manager.stop(endpoint_name)

        if result:
            formatter.print_success(f"Endpoint '{endpoint_name}' marked for stop")
            _print_record(config, formatter, result)
        else:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to stop endpoint: {e}") from e


@inference.command("start")
@click.argument("endpoint_name")
@pass_config
def inference_start(config: Any, endpoint_name: Any) -> None:
    """Start a stopped inference endpoint.

    \b
    Examples:
        gco inference start my-llm
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        result = manager.start(endpoint_name)

        if result:
            formatter.print_success(f"Endpoint '{endpoint_name}' marked for start")
            _print_record(config, formatter, result)
        else:
            raise GCOError(
                f"Endpoint '{endpoint_name}' is not a stopped endpoint. If it was deleted "
                "or purged, redeploy it with 'gco inference deploy'."
            )

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to start endpoint: {e}") from e


def _warn_missing_regions(
    formatter: Any,
    endpoint_name: str,
    target_regions: list[str],
    deployed_regions: set[str],
) -> None:
    """Warn when deployed Regions are left out of an endpoint's Region list.

    Global Accelerator routes each request to the closest healthy Region, so a
    request for this endpoint can land in a Region that does not serve it and
    get a 404 there.
    """
    missing = sorted(deployed_regions - set(target_regions))
    if missing:
        formatter.print_warning(
            f"Endpoint '{endpoint_name}' is NOT deployed to: {', '.join(missing)}. "
            "Global Accelerator may route users to those regions where the endpoint "
            "won't exist. Add them with 'gco inference add-region'."
        )


@inference.command("add-region")
@click.argument("endpoint_name")
@click.argument("region")
@pass_config
def inference_add_region(config: Any, endpoint_name: Any, region: Any) -> None:
    """Add a Region to an existing inference endpoint.

    An endpoint keeps the Region list it was deployed with, so a Region added to
    the deployment later does not run it. This command adds REGION to that list;
    the inference monitor in REGION then creates the endpoint from its stored
    spec on its next pass. REGION must already run a GCO regional stack.

    \b
    Examples:
        gco inference add-region my-llm us-west-2
    """
    from ..aws_client import get_aws_client
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        endpoint = manager.get_endpoint(endpoint_name)
        if endpoint is None:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")
        current = list(endpoint.get("target_regions") or [])
        if region in current:
            formatter.print_info(
                f"Endpoint '{endpoint_name}' already targets {region}: {', '.join(current)}"
            )
            return
        deployed = set(get_aws_client(config).discover_regional_stacks())
        if region not in deployed:
            raise GCOError(
                f"No GCO regional stack is deployed in {region}. Deploy it first with "
                f"'gco stacks regions add {region} -y' and 'gco stacks deploy-all -y'."
            )
        result = manager.add_region(endpoint_name, region)
        if result is None:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")
        targets = list(result.get("target_regions") or [])
        formatter.print_success(f"Endpoint '{endpoint_name}' now targets: {', '.join(targets)}")
        formatter.print_info(
            f"The inference monitor in {region} creates the endpoint's resources. "
            f"Use 'gco inference status {endpoint_name}' to track progress."
        )
        _warn_missing_regions(formatter, endpoint_name, targets, deployed)
        if config.output_format != "table":
            formatter.print(result)
    except ValueError as e:
        raise GCOError(str(e)) from e
    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to add {region} to endpoint '{endpoint_name}': {e}") from e


@inference.command("remove-region")
@click.argument("endpoint_name")
@click.argument("region")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def inference_remove_region(config: Any, endpoint_name: Any, region: Any, yes: Any) -> None:
    """Remove a Region from an inference endpoint.

    The inference monitor in REGION deletes the endpoint's resources there, and
    the endpoint keeps serving from its other Regions. Removing the endpoint's
    last Region is refused; use 'gco inference stop' or 'gco inference delete'
    instead.

    \b
    Examples:
        gco inference remove-region my-llm us-west-2 -y
    """
    from ..aws_client import get_aws_client
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        endpoint = manager.get_endpoint(endpoint_name)
        if endpoint is None:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")
        current = list(endpoint.get("target_regions") or [])
        if region not in current:
            formatter.print_info(
                f"Endpoint '{endpoint_name}' does not target {region}: {', '.join(current)}"
            )
            return
        if current == [region]:
            raise GCOError(
                f"{region} is the only Region endpoint '{endpoint_name}' runs in. Use "
                f"'gco inference stop {endpoint_name}' or 'gco inference delete "
                f"{endpoint_name}' instead."
            )
        if not yes:
            confirm(
                f"Remove {region} from endpoint '{endpoint_name}'? Its resources in "
                f"{region} are deleted.",
                abort=True,
            )
        result = manager.remove_region(endpoint_name, region)
        if result is None:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")
        targets = list(result.get("target_regions") or [])
        formatter.print_success(f"Endpoint '{endpoint_name}' now targets: {', '.join(targets)}")
        formatter.print_info(
            f"The inference monitor in {region} deletes the endpoint's resources there."
        )
        try:
            deployed = set(get_aws_client(config).discover_regional_stacks())
        except Exception as lookup_error:
            formatter.print_warning(
                f"Could not list the deployed Regions ({lookup_error}); requests that "
                f"Global Accelerator sends to {region} for this endpoint get a 404."
            )
        else:
            _warn_missing_regions(formatter, endpoint_name, targets, deployed)
        if config.output_format != "table":
            formatter.print(result)
    except click.Abort:
        raise
    except ValueError as e:
        raise GCOError(str(e)) from e
    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to remove {region} from endpoint '{endpoint_name}': {e}") from e


@inference.command("delete")
@click.argument("endpoint_name")
@click.option(
    "--expected-owner-label",
    default=None,
    metavar="KEY=VALUE",
    hidden=True,
    help="Require an exact stored owner label in the same atomic delete-state update",
)
@click.option(
    "--expected-lifecycle-id",
    default=None,
    hidden=True,
    help="Require the immutable endpoint lifecycle observed by an automation client",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def inference_delete(
    config: Any,
    endpoint_name: Any,
    expected_owner_label: Any,
    expected_lifecycle_id: Any,
    yes: Any,
) -> None:
    """Delete an inference endpoint from all regions.

    The inference_monitor in each region deletes the endpoint's Kubernetes
    resources, then removes the weights --model-source synced to
    /models/<endpoint name> on the inference EFS volume.

    \b
    Examples:
        gco inference delete my-llm -y
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    owner_condition: tuple[str, str] | None = None
    if expected_owner_label is not None:
        label_name, separator, label_value = str(expected_owner_label).partition("=")
        if not separator or not label_name or not label_value:
            raise GCOError("--expected-owner-label must be KEY=VALUE")
        owner_condition = (label_name, label_value)
    lifecycle_condition = (
        str(expected_lifecycle_id).strip() if expected_lifecycle_id is not None else None
    )
    if lifecycle_condition == "":
        raise GCOError("--expected-lifecycle-id must be non-empty")
    if (owner_condition is None) != (lifecycle_condition is None):
        raise GCOError(
            "--expected-owner-label and --expected-lifecycle-id must be supplied together"
        )

    if not yes:
        confirm(f"Delete endpoint '{endpoint_name}' from all regions?", abort=True)

    try:
        manager = get_inference_manager(config)
        result = manager.delete(
            endpoint_name,
            expected_owner_label=owner_condition,
            expected_lifecycle_id=lifecycle_condition,
        )

        if result:
            formatter.print_success(
                f"Endpoint '{endpoint_name}' marked for deletion. "
                "The inference_monitor will clean up resources in each region."
            )
            _print_record(config, formatter, result)
        else:
            suffix = " or ownership/lifecycle condition failed" if owner_condition else ""
            raise GCOError(f"Endpoint '{endpoint_name}' not found{suffix}")

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to delete endpoint: {e}") from e


def _print_record(config: Any, formatter: Any, record: dict[str, Any]) -> None:
    """In JSON or YAML mode, print the endpoint record a mutation returned."""
    if config.output_format != "table":
        formatter.print(record)


def _note_stopped_endpoint(formatter: Any, endpoint_name: str, result: dict[str, Any]) -> bool:
    """Say that a stopped endpoint keeps a spec change until it is started.

    Returns:
        ``True`` when the endpoint is stopped and the note was printed.
    """
    if result.get("desired_state") != "stopped":
        return False
    formatter.print_info(
        f"Endpoint '{endpoint_name}' is stopped; the change takes effect when it starts "
        f"(gco inference start {endpoint_name})"
    )
    return True


@inference.command("update-image")
@click.argument("endpoint_name")
@click.option("--image", "-i", required=True, help="New container image")
@pass_config
def inference_update_image(config: Any, endpoint_name: Any, image: Any) -> None:
    """Update the container image for an inference endpoint.

    Triggers a rolling update across all target regions; a stopped endpoint
    keeps the new image and rolls it out when it starts. On a Mooncake
    endpoint the prefill, decode and store-role pods roll onto the new image;
    the prefill-decode proxy keeps its own proxy image.

    \b
    Examples:
        gco inference update-image my-llm -i vllm/vllm-openai:v0.34.0
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        result = manager.update_image(endpoint_name, image)

        if result:
            formatter.print_success(f"Endpoint '{endpoint_name}' image updated to {image}")
            if not _note_stopped_endpoint(formatter, endpoint_name, result):
                formatter.print_info("Rolling update will be applied by inference_monitor")
            _print_record(config, formatter, result)
        else:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to update image: {e}") from e


#: Why ``invoke`` can't build a Triton request from a prompt, and what to pass.
_TRITON_INVOKE_HINT = (
    "Triton serves models by name and takes input tensors, not a prompt: pass "
    "--path /v2/models/<model>/infer and --data with a KServe v2 inference request, "
    'e.g. --data \'{"inputs": [{"name": "INPUT0", "shape": [3], "datatype": "FP32", '
    '"data": [1, 2, 3]}]}\'. `gco inference models <name>` lists the loaded models.'
)


def _resolve_invoke_framework(persisted_framework: Any, image_lower: str) -> str:
    """Return the serving contract ``invoke``/``models`` should speak to an endpoint.

    The persisted ``framework`` wins; image heuristics only cover records
    created before the field existed. Anything unrecognised is treated as an
    OpenAI-compatible server.
    """
    if persisted_framework in ("vllm", "sglang"):
        return str(persisted_framework)
    if "vllm" in image_lower:
        return "vllm"
    if "sglang" in image_lower:
        return "sglang"
    if "tritonserver" in image_lower or "triton" in image_lower:
        return "triton"
    return "openai"


def _flag_value(args: list[str], flag: str) -> str | None:
    """The value of ``flag`` in ``args``, given as ``flag value`` or ``flag=value``."""
    for index, arg in enumerate(args):
        if arg == flag and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith(f"{flag}="):
            return arg.split("=", 1)[1]
    return None


def _openai_request_model(spec: dict[str, Any], *, vllm: bool) -> str | None:
    """The ``model`` an OpenAI-compatible request to this endpoint must name.

    Mirrors how the renderer starts vLLM: ``--served-model-name`` is the name
    the API answers to; otherwise the model the arguments name (``--model``,
    or the positional tag ``vllm serve`` takes first) wins over the ``MODEL``
    env convention. ``None`` means the spec doesn't say, including a model
    named inside a ``--config`` file, so the caller asks ``/v1/models``.
    """
    args = [str(arg) for arg in spec.get("args") or []]
    for flag in ("--served-model-name", "--model"):
        value = _flag_value(args, flag)
        if value:
            return value
    if vllm and args and not args[0].startswith("-"):
        return args[0]
    if vllm and any(arg == "--config" or arg.startswith("--config=") for arg in args):
        return None
    model = (spec.get("env") or {}).get("MODEL")
    return str(model) if model else None


def _model_named_only_by_env(spec: Any, model: str) -> bool:
    """True when ``model`` comes from the spec's ``MODEL`` alone, not its args."""
    if not isinstance(spec, dict) or (spec.get("env") or {}).get("MODEL") != model:
        return False
    args = [str(arg) for arg in spec.get("args") or []]
    if args and not args[0].startswith("-"):
        return False
    return all(_flag_value(args, flag) is None for flag in ("--served-model-name", "--model"))


def _served_model_hint(
    client: Any,
    *,
    endpoint_name: str,
    endpoint_path: str,
    requested_model: str,
    region: str | None,
    spec: Any,
) -> str | None:
    """Explain a 404 for a model the endpoint does not serve, or return None.

    Asks the endpoint's ``/v1/models`` which models it serves. The hint is
    given only when that inventory answers and leaves out the requested model,
    so a 404 with any other cause keeps the server's own message alone.
    """
    try:
        response = client.make_authenticated_request(
            method="GET",
            path=f"{endpoint_path}/v1/models",
            target_region=region,
        )
        if not response.ok:
            return None
        data = response.json().get("data", [])
        served = [str(item["id"]) for item in data if isinstance(item, dict) and item.get("id")]
    except Exception:  # nosec B110  # the hint is best-effort
        return None
    if not served or requested_model in served:
        return None

    region_flag = f" -r {region}" if region else ""
    example = json.dumps(
        {"model": served[0], "prompt": "Hello", "max_tokens": 50}, separators=(", ", ": ")
    )
    lines = [f"{endpoint_name} serves {', '.join(served)}, not {requested_model}."]
    if _model_named_only_by_env(spec, requested_model):
        lines.append(
            "vLLM does not read MODEL. Endpoints deployed with -e MODEL before v8.12.0 "
            "were started without it and serve vLLM's default model, and an upgrade does "
            f"not change a running endpoint. Recreate it to serve {requested_model}; see "
            "'Invoke Says the Model Does Not Exist' in docs/TROUBLESHOOTING.md."
        )
    lines.append(
        f"To call the served model now: gco inference invoke {endpoint_name}{region_flag} "
        f"-d '{example}'"
    )
    return "\n".join(lines)


def _partition_without_global_inference(api_gateway_region: Any) -> str | None:
    """The partition's title when its global API serves no inference requests, else ``None``.

    The global inference route goes through Global Accelerator, which the
    deployment creates only where :mod:`gco.partitions` records no gap for
    it. A Region the installed SDK does not know keeps the global route.
    """
    from gco.partitions import PARTITIONS, gap_for, partition_of

    partition = partition_of(str(api_gateway_region))
    if partition is None or gap_for(partition, "global_accelerator") is None:
        return None
    return PARTITIONS[partition].title


def _request_region(
    config: Any,
    client: Any,
    endpoint_name: str,
    endpoint: dict[str, Any],
    region: str | None,
) -> str | None:
    """The Region an ``invoke`` or ``health`` request goes to; ``None`` is the unpinned path.

    A named Region is kept. Otherwise the request would go to the global API,
    where Global Accelerator picks a Region without knowing which ones run
    the endpoint, or in regional API mode to the default Region. When that
    can miss, :func:`cli.inference.choose_request_region` names a Region that
    runs the endpoint, the request goes to that Region's regional API (as
    with ``-r``), and one line on stderr says so. An explicit ``--global-api``
    keeps the global path, and so does any failure to read what the choice
    needs, so the choice never turns a working request into an error.

    For the global API the deployed Regions are those of cdk.json's
    ``deployment_regions.regional`` that have a regional stack. A CLI with no
    such list (run outside a checkout) keeps the global path rather than scan
    every AWS Region before each request.
    """
    if region:
        return region
    context = click.get_current_context(silent=True)
    if context is not None and context.find_root().params.get("regional_api") is False:
        return None
    from ..config import _load_cdk_json
    from ..inference import choose_request_region, endpoint_target_regions

    targets = endpoint_target_regions(endpoint)
    if not targets:
        return None
    try:
        if config.use_regional_api is True:
            current = str(config.default_region)
            chosen = choose_request_region(endpoint, (), current_region=current)
            reason = f"{endpoint_name} does not run in {current}, the default Region"
            hint = "pass -r to choose the Region"
        elif (title := _partition_without_global_inference(config.api_gateway_region)) is not None:
            chosen = choose_request_region(endpoint, (), global_route=False)
            reason = f"{endpoint_name}: the global API serves no inference requests in {title}"
            hint = "pass -r to choose the Region"
        else:
            # Without cdk.json's Regions, discovery scans every AWS Region.
            if not _load_cdk_json().get("regional"):
                return None
            deployed = set(client.discover_regional_stacks())
            chosen = choose_request_region(endpoint, deployed)
            known = len(deployed.union(targets))
            reason = f"{endpoint_name} runs in {len(targets)} of {known} Regions"
            hint = "pass --global-api to use the global endpoint"
        # A Region without a regional API bridge cannot take the request.
        if chosen is None or client.get_regional_api_endpoint(chosen) is None:
            return None
    except Exception:
        # Best effort: a choice that cannot be made leaves the unpinned path.
        return None
    print(f"ℹ {reason}; sending the request to {chosen} ({hint})", file=sys.stderr)
    return chosen


_SGLANG_SERVER_INFO_IDENTITY_KEYS = (
    "model_path",
    "served_model_name",
    "revision",
    "tokenizer_path",
    "version",
)


@inference.command("invoke")
@click.argument("endpoint_name")
@click.option("--prompt", "-p", help="Text prompt to send")
@click.option("--data", "-d", help="Raw JSON body to send (overrides --prompt)")
@click.option(
    "--path",
    "api_path",
    default=None,
    help=(
        "API sub-path under the endpoint, starting with '/' and without '.' or '..' "
        "segments, literal or percent-encoded (default: auto-detect from framework)"
    ),
)
@click.option(
    "--region",
    "-r",
    help=(
        "Target region for the request (default: the global endpoint, or a Region that "
        "runs the endpoint when it runs in only some Regions)"
    ),
)
@click.option(
    "--max-tokens", type=int, default=100, help="Maximum tokens to generate (default: 100)"
)
@click.option(
    "--stream/--no-stream",
    default=None,
    help="Enable or disable incremental response streaming. Raw JSON with "
    "'stream': true enables streaming automatically.",
)
@pass_config
def inference_invoke(  # noqa: C901 - predates the complexity limit
    config: Any,
    endpoint_name: Any,
    prompt: Any,
    data: Any,
    api_path: Any,
    region: Any,
    max_tokens: Any,
    stream: Any,
) -> None:
    """Send a request to an inference endpoint and print the response.

    Automatically discovers the endpoint's stored API path (the legacy
    ``ingress_path`` record field) and routes the request through API Gateway
    with SigV4 authentication.

    Without --region, a request for an endpoint that runs in only some of the
    deployed Regions goes to the regional API of one of them, the first that
    is running with ready replicas, and a line on stderr names it. The root
    option --global-api keeps the global endpoint.

    \b
    Examples:
        gco inference invoke my-llm -p "What is GPU orchestration?"

    \b
        gco inference invoke my-llm -d '{"prompt": "Hello", "max_tokens": 50}'

    \b
        gco inference invoke my-llm -p "Explain K8s" --path /v1/completions

    \b
        gco inference invoke d1-decisions --path /v1/systemone \\
            -d '{"state": "Shipped 9 days late", "questions": {"late": {"type": "noul"}}}'
    \b
        gco inference invoke d1-decisions --path /v1/decisions \\
            -d '{"model": "LiquidAI/d1-3B", "input": "Shipped 9 days late",
                 "questions": [{"type": "predicate", "instructions": "Late?"}]}'
    """
    import json as _json

    from ..aws_client import checked_api_sub_path, get_aws_client
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    if not prompt and not data:
        raise GCOError("Provide --prompt (-p) or --data (-d)")

    if api_path is not None:
        # Appended to the endpoint's path as given: a '..' segment (or a
        # missing leading '/') would send the request to another route.
        try:
            checked_api_sub_path(api_path)
        except ValueError as e:
            raise GCOError(f"--path: {e}") from e

    try:
        # Look up the endpoint's stored API prefix and serving spec. The record
        # retains the historical ``ingress_path`` field name for compatibility;
        # requests still traverse only the shared authenticated Ingress.
        manager = get_inference_manager(config)
        endpoint = manager.get_endpoint(endpoint_name)
        if not endpoint:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

        endpoint_path = endpoint.get("ingress_path", f"/inference/{endpoint_name}")
        spec = endpoint.get("spec", {})
        image = spec.get("image", "") if isinstance(spec, dict) else ""
        image_lower = image.lower() if isinstance(image, str) else ""
        persisted_framework = spec.get("framework") if isinstance(spec, dict) else None

        parsed_data: dict[str, Any] | None = None
        if data:
            parsed_json = _json.loads(data)
            if not isinstance(parsed_json, dict):
                raise ValueError("--data must contain a JSON object")
            parsed_data = parsed_json

        # An explicit flag wins over the body. Without a flag, raw OpenAI JSON
        # can opt into streamed transport by carrying its normal stream field.
        if stream is None:
            stream_response = parsed_data is not None and parsed_data.get("stream") is True
        else:
            stream_response = bool(stream)
        if parsed_data is not None and stream is not None:
            parsed_data["stream"] = stream_response

        # Persisted framework is authoritative for neutral/private image names;
        # image heuristics remain only for legacy records created before that
        # field existed.
        resolved_framework = _resolve_invoke_framework(persisted_framework, image_lower)
        if resolved_framework == "triton" and (api_path is None or parsed_data is None):
            # Triton has no prompt API: an inference request names a model and
            # carries its input tensors, so neither can be guessed here.
            raise GCOError(_TRITON_INVOKE_HINT)
        if api_path is None:
            # Native SGLang API; streaming is a body flag on the same path.
            api_path = "/generate" if resolved_framework == "sglang" else "/v1/completions"

        full_path = f"{endpoint_path}{api_path}"

        # One client sends every request below, so the regional API of the
        # Region the request goes to is looked up once.
        client = get_aws_client(config)
        region = _request_region(config, client, endpoint_name, endpoint, region)

        # Build the request body.
        body: dict[str, Any]
        if parsed_data is not None:
            body = parsed_data
        else:
            assert prompt is not None
            if "generate" in api_path:
                # SGLang native format: the prompt travels as ``text`` and the
                # decoding controls under ``sampling_params``.
                body = {
                    "text": prompt,
                    "sampling_params": {"max_new_tokens": max_tokens},
                    "stream": stream_response,
                }
            elif "/v2/" in api_path:
                # A KServe v2 (Triton) path takes tensors; a prompt can't
                # become an inference request.
                raise GCOError(_TRITON_INVOKE_HINT)
            else:
                # OpenAI-compatible (vLLM, etc.)
                # Determine model name for OpenAI-compatible request
                model_name = endpoint_name
                if isinstance(spec, dict):
                    is_vllm = persisted_framework == "vllm" or "vllm" in image_lower
                    model_name = _openai_request_model(spec, vllm=is_vllm) or endpoint_name
                    # Default for vLLM with no explicit model — auto-detect
                    # by querying /v1/models on the running endpoint
                    if model_name == endpoint_name and is_vllm:
                        try:
                            models_path = f"/inference/{endpoint_name}/v1/models"
                            models_resp = client.make_authenticated_request(
                                method="GET",
                                path=models_path,
                                target_region=region,
                            )
                            if models_resp.ok:
                                models_data = models_resp.json().get("data", [])
                                if models_data:
                                    model_name = models_data[0]["id"]
                        except Exception:  # nosec B110  # discovery is best-effort
                            pass  # Fall through to endpoint_name as model
                body = {"model": model_name, "max_tokens": max_tokens, "stream": stream_response}
                if api_path.rstrip("/").endswith("/chat/completions"):
                    # The chat API takes messages, not a prompt: the prompt
                    # becomes a single user turn.
                    body["messages"] = [{"role": "user", "content": prompt}]
                else:
                    body["prompt"] = prompt

        # The OpenAI-compatible model name this request asks for, if any. A
        # 404 for it is checked against what the endpoint actually serves.
        requested_model = body.get("model") if resolved_framework in ("vllm", "openai") else None

        def _report_http_error() -> None:
            formatter.print_error(f"HTTP {response.status_code}: {response.text[:500]}")
            if response.status_code == 404 and isinstance(requested_model, str):
                hint = _served_model_hint(
                    client,
                    endpoint_name=endpoint_name,
                    endpoint_path=endpoint_path,
                    requested_model=requested_model,
                    region=region,
                    spec=spec,
                )
                if hint:
                    formatter.print_info(hint)
            sys.exit(1)

        if stream_response:
            # Keep streamed stdout byte-for-byte pipeline-friendly; request
            # metadata belongs on stderr when the response itself is streamed.
            print(f"ℹ POST {full_path}", file=sys.stderr)
        else:
            formatter.print_info(f"POST {full_path}")

        # Make the authenticated request. ``stream=True`` prevents requests
        # from preloading the body so chunks can reach stdout as they arrive.
        response = client.make_authenticated_request(
            method="POST",
            path=full_path,
            body=body,
            target_region=region,
            stream=stream_response,
        )

        if stream_response:
            try:
                if not response.ok:
                    _report_http_error()

                # Requests assumes ISO-8859-1 for text/* without a declared
                # charset. Model token streams are UTF-8 in practice, so honor
                # only an explicit response charset and otherwise use UTF-8.
                content_type = response.headers.get("content-type", "")
                encoding = "utf-8"
                if isinstance(content_type, str):
                    parsed_content_type = Message()
                    parsed_content_type["content-type"] = content_type
                    declared_charset = parsed_content_type.get_content_charset()
                    if declared_charset is not None:
                        try:
                            codecs.lookup(declared_charset)
                        except LookupError:
                            pass
                        else:
                            encoding = declared_charset

                decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
                for chunk in response.iter_content(chunk_size=8192, decode_unicode=False):
                    if not chunk:
                        continue
                    output = chunk if isinstance(chunk, str) else decoder.decode(chunk)
                    if output:
                        sys.stdout.write(output)
                        sys.stdout.flush()
                remainder = decoder.decode(b"", final=True)
                if remainder:
                    sys.stdout.write(remainder)
                    sys.stdout.flush()
            finally:
                response.close()
            return

        # Buffered responses retain the friendly extraction used by the CLI.
        if response.ok:
            try:
                resp_json = response.json()
                # Extract the generated text for common formats
                text = None
                if "choices" in resp_json:
                    # OpenAI format
                    choices = resp_json["choices"]
                    if choices:
                        text = choices[0].get("text") or choices[0].get("message", {}).get(
                            "content"
                        )
                elif isinstance(resp_json, dict) and isinstance(resp_json.get("text"), str):
                    # SGLang native /generate format
                    text = resp_json["text"]

                if text and config.output_format == "table":
                    print(f"\n{text.strip()}\n")
                else:
                    emit_structured_document(
                        resp_json,
                        output_format="json",
                        rendered=_json.dumps(resp_json, indent=2),
                    )
            except _json.JSONDecodeError:
                print(response.text)
        else:
            _report_http_error()

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to invoke endpoint: {e}") from e


@inference.command("canary")
@click.argument("endpoint_name")
@click.option("--image", "-i", required=True, help="New container image for canary")
@click.option(
    "--weight",
    "-w",
    default=10,
    type=int,
    help="Percentage of traffic to canary (1-99, default: 10)",
)
@click.option(
    "--replicas", "-r", default=1, type=int, help="Number of canary replicas (default: 1)"
)
@pass_config
def inference_canary(
    config: Any, endpoint_name: Any, image: Any, weight: Any, replicas: Any
) -> None:
    """Start a canary deployment with a new image.

    Routes a percentage of traffic to the canary while the primary
    continues serving the rest. Use 'promote' to make the canary
    the new primary, or 'rollback' to remove it.

    \b
    Examples:
        gco inference canary my-llm -i vllm/vllm-openai:v0.34.0 --weight 10
        gco inference canary my-llm -i new-image:latest -w 25 -r 2
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        result = manager.canary_deploy(endpoint_name, image, weight=weight, replicas=replicas)

        if not result:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

        formatter.print_success(
            f"Canary started: {weight}% traffic → {image} ({replicas} replica(s))"
        )
        _note_stopped_endpoint(formatter, endpoint_name, result)
        formatter.print_info(f"Monitor with: gco inference status {endpoint_name}")
        formatter.print_info(f"Promote with: gco inference promote {endpoint_name}")
        formatter.print_info(f"Rollback with: gco inference rollback {endpoint_name}")
        _print_record(config, formatter, result)

    except ValueError as e:
        raise GCOError(str(e)) from e
    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to start canary: {e}") from e


@inference.command("promote")
@click.argument("endpoint_name")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def inference_promote(config: Any, endpoint_name: Any, yes: Any) -> None:
    """Promote the canary to primary.

    Replaces the primary image with the canary image and removes
    the canary deployment. All traffic goes to the new image.

    \b
    Examples:
        gco inference promote my-llm -y
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        endpoint = manager.get_endpoint(endpoint_name)

        if not endpoint:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

        canary = endpoint.get("spec", {}).get("canary")
        if not canary:
            raise GCOError(f"Endpoint '{endpoint_name}' has no active canary")

        if not yes:
            current_image = endpoint.get("spec", {}).get("image", "unknown")
            interactive_echo(f"  Current primary: {current_image}")
            interactive_echo(f"  Canary image:    {canary.get('image', 'unknown')}")
            interactive_echo(f"  Canary weight:   {canary.get('weight', 0)}%")
            confirm("  Promote canary to primary?", abort=True)

        result = manager.promote_canary(endpoint_name)
        if result:
            new_image = result.get("spec", {}).get("image", "unknown")
            formatter.print_success(f"Promoted: all traffic now serving {new_image}")
            _note_stopped_endpoint(formatter, endpoint_name, result)
            _print_record(config, formatter, result)
        else:
            raise GCOError("Promotion failed")

    except click.Abort:
        raise
    except ValueError as e:
        raise GCOError(str(e)) from e
    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to promote canary: {e}") from e


@inference.command("rollback")
@click.argument("endpoint_name")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def inference_rollback(config: Any, endpoint_name: Any, yes: Any) -> None:
    """Remove the canary deployment, keeping the primary unchanged.

    All traffic returns to the primary deployment.

    \b
    Examples:
        gco inference rollback my-llm -y
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        endpoint = manager.get_endpoint(endpoint_name)

        if not endpoint:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

        canary = endpoint.get("spec", {}).get("canary")
        if not canary:
            raise GCOError(f"Endpoint '{endpoint_name}' has no active canary")

        if not yes:
            interactive_echo(f"  Canary image:  {canary.get('image', 'unknown')}")
            interactive_echo(f"  Canary weight: {canary.get('weight', 0)}%")
            confirm("  Remove canary and restore full traffic to primary?", abort=True)

        result = manager.rollback_canary(endpoint_name)
        if result:
            primary_image = result.get("spec", {}).get("image", "unknown")
            formatter.print_success(f"Rolled back: all traffic now serving {primary_image}")
            _note_stopped_endpoint(formatter, endpoint_name, result)
            _print_record(config, formatter, result)
        else:
            raise GCOError("Rollback failed")

    except click.Abort:
        raise
    except ValueError as e:
        raise GCOError(str(e)) from e
    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to rollback canary: {e}") from e


@inference.command("health")
@click.argument("endpoint_name")
@click.option(
    "--region",
    "-r",
    help=(
        "Target region to check (default: the global endpoint, or a Region that runs "
        "the endpoint when it runs in only some Regions)"
    ),
)
@pass_config
def inference_health(config: Any, endpoint_name: Any, region: Any) -> None:
    """Check if an inference endpoint is healthy and ready to serve.

    Hits the endpoint's health check path and reports status and latency.
    Without --region, the request goes where 'gco inference invoke' would
    send it: for an endpoint that runs in only some of the deployed Regions,
    the regional API of one of them, named in a line on stderr.

    \b
    Examples:
        gco inference health my-llm

    \b
        gco inference health my-llm -r us-east-1
    """
    import time as _time

    from ..aws_client import get_aws_client
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        endpoint = manager.get_endpoint(endpoint_name)
        if not endpoint:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

        endpoint_path = endpoint.get("ingress_path", f"/inference/{endpoint_name}")
        spec = endpoint.get("spec", {})
        health_path = (
            spec.get("health_check_path", "/health") if isinstance(spec, dict) else "/health"
        )
        full_path = f"{endpoint_path}{health_path}"

        client = get_aws_client(config)
        region = _request_region(config, client, endpoint_name, endpoint, region)
        start = _time.monotonic()
        response = client.make_authenticated_request(
            method="GET",
            path=full_path,
            target_region=region,
        )
        latency_ms = (_time.monotonic() - start) * 1000

        result = {
            "endpoint": endpoint_name,
            "status": "healthy" if response.ok else "unhealthy",
            "http_status": response.status_code,
            "latency_ms": round(latency_ms, 1),
            "path": full_path,
        }

        try:
            result["body"] = response.json()
        except Exception:
            result["body"] = response.text[:200] if response.text else None

        if config.output_format == "table":
            status_icon = "✓" if response.ok else "✗"
            formatter.print_info(
                f"{status_icon} {endpoint_name}: {result['status']} "
                f"(HTTP {response.status_code}, {result['latency_ms']}ms)"
            )
        else:
            formatter.print(result)

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Health check failed: {e}") from e


@inference.command("models")
@click.argument("endpoint_name")
@click.option(
    "--framework",
    type=click.Choice(["vllm", "sglang"]),
    default=None,
    help="Runtime metadata contract (default: persisted endpoint framework or vLLM).",
)
@click.option("--region", "-r", help="Target region to query")
@pass_config
def inference_models(
    config: Any,
    endpoint_name: Any,
    framework: Any,
    region: Any,
) -> None:
    """Read exact model identity from vLLM /v1/models or SGLang /server_info.

    vLLM's OpenAI inventory is printed as returned, and so is a Triton
    endpoint's /v2/models/stats, which names every loaded model and version
    (Triton has no model list of its own). For SGLang the command
    reads ``/server_info`` (the launcher arguments the running server
    resolved) and prints only the identity fields — ``model_path``,
    ``served_model_name``, ``revision``, ``tokenizer_path`` and ``version`` —
    so the exact model *and* the exact revision the process was started with
    are visible without the multi-kilobyte scheduler state that endpoint also
    carries.
    """
    import json as _json

    from ..aws_client import get_aws_client
    from ..inference import get_inference_manager

    try:
        manager = get_inference_manager(config)
        endpoint = manager.get_endpoint(endpoint_name)
        if not endpoint:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

        ingress_path = endpoint.get("ingress_path", f"/inference/{endpoint_name}")
        spec = endpoint.get("spec")
        persisted_framework = spec.get("framework") if isinstance(spec, dict) else None
        image = spec.get("image") if isinstance(spec, dict) else None
        image_lower = image.lower() if isinstance(image, str) else ""
        if persisted_framework is not None and persisted_framework not in ("vllm", "sglang"):
            raise ValueError("endpoint has an unsupported persisted inference framework")
        selected_framework = framework or _resolve_invoke_framework(
            persisted_framework, image_lower
        )
        if selected_framework not in ("vllm", "sglang", "triton"):
            # Unknown OpenAI-compatible images publish no model identity
            # document this command knows how to read; the OpenAI inventory is
            # the closest thing to one.
            selected_framework = "vllm"
        # Triton has no model list; its statistics extension reports every
        # loaded model by name and version, which is the inventory we need.
        model_path = {
            "vllm": "v1/models",
            "sglang": "server_info",
            "triton": "v2/models/stats",
        }[selected_framework]
        full_path = f"{ingress_path}/{model_path}"

        client = get_aws_client(config)
        response = client.make_authenticated_request(
            method="GET",
            path=full_path,
            target_region=region,
        )

        if response.ok:
            try:
                resp_json = response.json()
                if selected_framework == "sglang":
                    if not isinstance(resp_json, dict):
                        raise ValueError("SGLang /server_info did not return a JSON object")
                    resp_json = {
                        key: resp_json[key]
                        for key in _SGLANG_SERVER_INFO_IDENTITY_KEYS
                        if key in resp_json
                    }
                emit_structured_document(
                    resp_json,
                    output_format="json",
                    rendered=_json.dumps(resp_json, indent=2),
                )
            except _json.JSONDecodeError:
                print(response.text)
        else:
            raise GCOError(f"HTTP {response.status_code}: {response.text[:500]}")

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to list models: {e}") from e


@inference.command("set-topology")
@click.argument("endpoint_name")
@click.option(
    "--prefill",
    required=True,
    type=int,
    help="Prefill (X) instance count for the XpYd topology.",
)
@click.option(
    "--decode",
    required=True,
    type=int,
    help="Decode (Y) instance count for the XpYd topology.",
)
@pass_config
def inference_set_topology(config: Any, endpoint_name: Any, prefill: Any, decode: Any) -> None:
    """Resize a disaggregated endpoint's prefill/decode topology.

    Updates the endpoint's prefill (X) and decode (Y) instance counts and
    re-triggers reconciliation so each region's monitor adjusts the role
    replica counts. Both counts must be integers in the range 1..1000.

    \b
    Examples:
        gco inference set-topology llama-pd --prefill 3 --decode 2
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_inference_manager(config)
        result = manager.set_topology(endpoint_name, prefill, decode)

        if result:
            formatter.print_success(
                f"Endpoint '{endpoint_name}' topology set to {prefill}p{decode}d"
            )
            if not _note_stopped_endpoint(formatter, endpoint_name, result):
                formatter.print_info(
                    "The inference_monitor will adjust prefill and decode "
                    "replica counts in each region."
                )
            if config.output_format != "table":
                formatter.print(result)
        else:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

    except ValueError as e:
        raise GCOError(str(e)) from e
    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to set topology: {e}") from e


@inference.command("configure-store")
@click.argument("endpoint_name")
@click.option(
    "--cold-tier/--no-cold-tier",
    "cold_tier",
    default=None,
    help="Deprecated, no effect on the pods; removed in the next major release. "
    "Records store.cold_tier_enabled in the spec, but the pods' Mooncake store "
    "has no S3 tier. --cold-tier also enables the store, as --enable-store does.",
)
@click.option(
    "--offload",
    type=click.Choice(["cpu", "disk", "none"]),
    default=None,
    help="Deprecated, no effect on the pods; removed in the next major release. "
    "Records store.offload in the spec, but vLLM sets up the pods' Mooncake "
    "store without offload.",
)
@click.option(
    "--global-segment-size",
    type=int,
    default=None,
    help="Global segment size in bytes for the KV-cache store.",
)
@click.option(
    "--local-buffer-size",
    type=int,
    default=None,
    help="Local buffer size in bytes for the KV-cache store.",
)
@click.option(
    "--enable-store/--disable-store",
    "enabled",
    default=None,
    help="Enable or disable the shared KV-cache store.",
)
@pass_config
def inference_configure_store(
    config: Any,
    endpoint_name: Any,
    cold_tier: Any,
    offload: Any,
    global_segment_size: Any,
    local_buffer_size: Any,
    enabled: Any,
) -> None:
    """Update the shared KV-cache store on a Mooncake endpoint.

    Merges the given settings into the endpoint's existing KV-cache store
    configuration and re-triggers reconciliation so each region's monitor picks
    up the change; a change to whether the store is on or to its pool sizes
    rolls the role pods onto the re-rendered mooncake.json. At least one
    setting is required; without one nothing is changed. --cold-tier,
    --no-cold-tier and --offload are deprecated: they are recorded in the spec
    and have no effect on the pods.

    \b
    Examples:
        gco inference configure-store my-llm --local-buffer-size 2147483648
        gco inference configure-store my-llm --global-segment-size 8589934592
    """
    from ..inference import get_inference_manager

    formatter = get_output_formatter(config)

    # With no setting to change, write nothing: merging no flags onto the
    # current block and writing it back would redeploy the endpoint.
    settings = (enabled, cold_tier, offload, global_segment_size, local_buffer_size)
    if all(setting is None for setting in settings):
        raise GCOError(
            "No store settings given. Pass --global-segment-size, --local-buffer-size, "
            "--enable-store or --disable-store; nothing was changed."
        )
    if cold_tier is not None:
        formatter.print_warning(
            _deprecated_store_setting("--cold-tier" if cold_tier else "--no-cold-tier")
        )
    if offload is not None:
        formatter.print_warning(_deprecated_store_setting("--offload"))

    try:
        manager = get_inference_manager(config)
        endpoint = manager.get_endpoint(endpoint_name)
        if not endpoint:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

        # Merge onto the endpoint's current store block so changing one field
        # does not drop the others.
        spec = endpoint.get("spec", {}) if isinstance(endpoint, dict) else {}
        mooncake = spec.get("mooncake", {}) if isinstance(spec, dict) else {}
        previous = dict(mooncake.get("store") or {})
        store_config = dict(previous)

        if enabled is not None:
            store_config["enabled"] = enabled
        if cold_tier is not None:
            store_config["cold_tier_enabled"] = cold_tier
            if cold_tier:
                # --cold-tier has always enabled the store as well; the
                # deprecated flag keeps doing so, so scripts see no change.
                store_config["enabled"] = True
        if offload is not None:
            store_config["offload"] = offload
        if global_segment_size is not None:
            store_config["global_segment_size"] = global_segment_size
        if local_buffer_size is not None:
            store_config["local_buffer_size"] = local_buffer_size

        result = manager.configure_store(endpoint_name, store_config)
        if result:
            formatter.print_success(f"Endpoint '{endpoint_name}' store configuration updated")
            # Only these store settings reach mooncake.json; the deprecated
            # cold-tier and offload settings are recorded and never rendered.
            pods_affected = any(
                str(store_config.get(key)) != str(previous.get(key))
                for key in ("enabled", "global_segment_size", "local_buffer_size")
            )
            if not _note_stopped_endpoint(formatter, endpoint_name, result):
                formatter.print_info(
                    "The inference_monitor will re-render the KV-cache store "
                    "configuration in each region and roll the role pods onto it."
                    if pods_affected
                    else "No setting the role pods read changed, so they keep running."
                )
            if config.output_format != "table":
                formatter.print(result)
        else:
            raise GCOError(f"Endpoint '{endpoint_name}' not found")

    except ValueError as e:
        raise GCOError(str(e)) from e
    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to configure store: {e}") from e


@inference.command("populate-kv")
@click.argument("endpoint_name")
@click.argument("local_path")
@click.option(
    "--region",
    "-r",
    required=True,
    help="Region whose general-purpose bucket receives the upload.",
)
@pass_config
def inference_populate_kv(config: Any, endpoint_name: Any, local_path: Any, region: Any) -> None:
    """Deprecated: upload files to mooncake-kv/<endpoint>/, which nothing reads.

    Uploads a local file or directory to the region's general-purpose bucket
    under mooncake-kv/<endpoint>/. Nothing reads these objects: the pods'
    Mooncake store has no S3 tier, and an uploaded object is never a cache
    entry. No lifecycle rule expires them and the bucket is versioned, so they
    cost storage until you delete them and their noncurrent versions. The
    command will be removed in the next major release.

    \b
    Examples:
        gco inference populate-kv my-llm ./kv-warm-set/ --region us-east-1
    """
    from ..models import get_regional_bucket_manager

    formatter = get_output_formatter(config)
    formatter.print_warning(_POPULATE_KV_DEPRECATION)

    try:
        manager = get_regional_bucket_manager(config)
        formatter.print_info(
            f"Uploading {local_path} to mooncake-kv/{endpoint_name}/ in the "
            f"general-purpose bucket of '{region}'..."
        )
        result = manager.populate_kv_cache(local_path, region, endpoint_name)

        formatter.print_success(
            f"Uploaded {result['files_uploaded']} file(s) to {result['s3_uri']}"
        )

        if config.output_format != "table":
            formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to populate KV cache: {e}") from e
