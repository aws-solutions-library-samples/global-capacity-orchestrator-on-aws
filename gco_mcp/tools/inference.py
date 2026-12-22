"""Inference endpoint management MCP tools."""

import asyncio
import contextlib
import json
from typing import Any, Literal

from .. import cli_runner
from ..audit import audit_logged
from ..feature_flags import FLAG_DESTRUCTIVE_OPERATIONS, FLAG_MODEL_UPLOAD, is_enabled
from ..local_data import resolve_local_path, stage_upload_path
from ..server import mcp

#: The ``warnings`` entries ``configure_mooncake_store`` and ``populate_kv_cache``
#: add to the CLI's JSON result. The CLI prints the same deprecations on
#: stderr, which a successful MCP call does not return.
STORE_SETTING_DEPRECATION = (
    "cold_tier and offload are deprecated and will be removed in the next major "
    "release: they are recorded in the endpoint spec (store.cold_tier_enabled, "
    "store.offload) and have no effect on the pods, because the pods' Mooncake "
    "store has no S3 tier and is set up without offload."
)
POPULATE_KV_DEPRECATION = (
    "populate_kv_cache is deprecated and will be removed in the next major release: "
    "nothing reads the objects it uploads under mooncake-kv/<endpoint>/, because "
    "the pods' Mooncake store has no S3 tier and an uploaded object is never a "
    "cache entry."
)


def _with_warning(result: str, warning: str) -> str:
    """Return the CLI's JSON ``result`` with ``warning`` appended to its ``warnings``.

    A result that is not a JSON object (never the case for the two commands
    that use this) is returned unchanged.
    """
    try:
        document = json.loads(result)
    except ValueError:
        return result
    if not isinstance(document, dict):
        return result
    existing = document.get("warnings")
    document["warnings"] = [*(existing if isinstance(existing, list) else []), warning]
    return json.dumps(document)


async def _ctx_warning(message: str) -> None:
    """Emit ``ctx.warning(...)`` from inside a tool body, no-op when no Context.

    The destructive ``delete_inference`` tool runs short — we don't need the
    full long-task progress stack, just an audited warning back to the
    operator (and the audit log via the middleware spy).
    """
    try:
        from fastmcp.server.dependencies import get_context

        ctx = get_context()
    except Exception:
        return
    with contextlib.suppress(Exception):
        await ctx.warning(message)


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def deploy_inference(
    name: str,
    image: str,
    gpu_count: int = 1,
    replicas: int = 1,
    port: int = 8000,
    region: str | None = None,
    env_vars: list[str] | None = None,
    framework: str | None = None,
    extra_args: list[str] | None = None,
    capacity_type: Literal["on-demand", "spot", "hyperpod"] | None = None,
    allow_local_zones: bool = False,
) -> str:
    """Deploy an inference endpoint across regions.

    The model to serve is ``MODEL=<id-or-path>`` in ``env_vars``: vLLM and
    SGLang both take it from there. Servers without a strict adapter, such as
    Triton, need their command in ``extra_args`` (for Triton,
    ``["tritonserver", "--model-repository=/models/<name>"]``).

    Args:
        name: Endpoint name (e.g. my-llm).
        image: Container image (e.g. vllm/vllm-openai:v0.35.0).
        gpu_count: GPUs per replica.
        replicas: Number of replicas per region.
        port: Container port.
        region: Target region(s). Omit for all deployed regions.
        env_vars: Environment variables as KEY=VALUE strings.
        framework: Strict serving adapter, ``vllm`` or ``sglang``. Omit to let
            the image name decide.
        extra_args: Container arguments, one token per entry, appended in order.
        capacity_type: Pin the pods to one node capacity type. Omit (the
            default) to add no selector: a node launched for the pod is Spot
            when Spot is available and On-Demand otherwise, and the pod may
            land on any existing node with room. ``spot`` pins to Spot with no
            fallback (pods stay Pending while Spot is unavailable);
            ``on-demand`` pins to On-Demand, the choice for production and
            single-replica endpoints; ``hyperpod`` pins to the Region's
            SageMaker HyperPod nodes (cdk.json ``hyperpod``; pods stay Pending
            without them).
        allow_local_zones: Let the model pods run in each target Region's
            AWS Local Zones (cdk.json ``local_zones``) when its Availability
            Zones cannot place them; requests still enter through the Region
            (see docs/LOCAL_ZONES.md).
    """
    args = [
        "inference",
        "deploy",
        name,
        "-i",
        image,
        "--gpu-count",
        str(gpu_count),
        "--replicas",
        str(replicas),
        "--port",
        str(port),
    ]
    if region:
        args += ["-r", region]
    for env in env_vars or []:
        args += ["-e", env]
    if framework:
        args += ["--framework", framework]
    # The ``--extra-args=<token>`` form keeps a token that starts with "--"
    # from being read as an option of its own.
    args += [f"--extra-args={token}" for token in extra_args or []]
    if capacity_type:
        args += ["--capacity-type", capacity_type]
    if allow_local_zones:
        args.append("--allow-local-zones")
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "inference"})
@audit_logged
def list_inference_endpoints(state: str | None = None, region: str | None = None) -> str:
    """List all inference endpoints.

    Args:
        state: Filter by state (deploying, running, stopped, deleted).
        region: Filter by region.
    """
    args = ["inference", "list"]
    if state:
        args += ["--state", state]
    if region:
        args += ["-r", region]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "inference"})
@audit_logged
def inference_status(name: str) -> str:
    """Get detailed status of an inference endpoint including per-region breakdown.

    Args:
        name: Endpoint name.
    """
    return cli_runner._run_cli("inference", "status", name)


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def scale_inference(name: str, replicas: int) -> str:
    """Scale an inference endpoint.

    Args:
        name: Endpoint name.
        replicas: Target replica count.
    """
    return cli_runner._run_cli("inference", "scale", name, "--replicas", str(replicas))


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def update_inference_image(name: str, image: str) -> str:
    """Rolling update of an inference endpoint's container image.

    A stopped endpoint stays stopped and rolls the new image out when started.

    Args:
        name: Endpoint name.
        image: New container image.
    """
    return cli_runner._run_cli("inference", "update-image", name, "-i", image)


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def stop_inference(name: str) -> str:
    """Stop an inference endpoint (scales to zero, keeps config).

    Args:
        name: Endpoint name.
    """
    return cli_runner._run_cli("inference", "stop", name, "-y")


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def start_inference(name: str) -> str:
    """Start a stopped inference endpoint.

    Args:
        name: Endpoint name.
    """
    return cli_runner._run_cli("inference", "start", name)


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def add_inference_region(name: str, region: str) -> str:
    """Add a Region to an existing inference endpoint.

    An endpoint keeps the Region list it was deployed with, so a Region added
    to the deployment later does not run it until it is added here. The
    inference monitor in that Region then creates the endpoint from its stored
    spec. The Region must already run a GCO regional stack.

    Args:
        name: Endpoint name.
        region: Deployed GCO Region to add (e.g. ``us-west-2``).
    """
    return cli_runner._run_cli("inference", "add-region", name, region)


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def remove_inference_region(name: str, region: str) -> str:
    """Remove a Region from an inference endpoint.

    The inference monitor in that Region deletes the endpoint's resources
    there; the endpoint keeps serving from its other Regions and the Region can
    be added back. Removing the endpoint's last Region is refused.

    Args:
        name: Endpoint name.
        region: Region to remove.
    """
    return cli_runner._run_cli("inference", "remove-region", name, region, "-y")


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def deploy_disaggregated_inference(
    name: str,
    image: str | None = None,
    prefill: int = 1,
    decode: int = 1,
    mooncake_mode: str = "disaggregated",
    gpu_count: int = 1,
    port: int = 8000,
    region: str | None = None,
    env_vars: list[str] | None = None,
) -> str:
    """Deploy a split prefill/decode (XpYd) inference endpoint.

    Registers an endpoint that serves the prefill and decode phases on
    separate roles backed by a shared KV-cache store. When no image is
    supplied the deploy falls back to the default upstream Mooncake-enabled
    vLLM image.

    Args:
        name: Endpoint name (e.g. llama-pd).
        image: Container image. Omit to use the default upstream
            Mooncake-enabled vLLM image.
        prefill: Prefill (X) instance count for the topology.
        decode: Decode (Y) instance count for the topology.
        mooncake_mode: Serving mode: disaggregated, store, or both.
        gpu_count: GPUs per replica.
        port: Container port.
        region: Target region(s). Omit for all deployed regions.
        env_vars: Environment variables as KEY=VALUE strings.
    """
    args = [
        "inference",
        "deploy",
        name,
        "--mooncake-mode",
        mooncake_mode,
        "--prefill-replicas",
        str(prefill),
        "--decode-replicas",
        str(decode),
        "--gpu-count",
        str(gpu_count),
        "--port",
        str(port),
    ]
    if image:
        args += ["-i", image]
    if region:
        args += ["-r", region]
    for env in env_vars or []:
        args += ["-e", env]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def set_mooncake_topology(name: str, prefill: int, decode: int) -> str:
    """Resize a disaggregated endpoint's prefill/decode topology.

    Updates the prefill (X) and decode (Y) instance counts and re-triggers
    reconciliation so each region adjusts its role replica counts. Both
    counts must be integers in the range 1..1000.

    Args:
        name: Endpoint name.
        prefill: New prefill (X) instance count.
        decode: New decode (Y) instance count.
    """
    return cli_runner._run_cli(
        "inference",
        "set-topology",
        name,
        "--prefill",
        str(prefill),
        "--decode",
        str(decode),
    )


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def configure_mooncake_store(
    endpoint_name: str,
    cold_tier: bool | None = None,
    offload: str | None = None,
    global_segment_size: int | None = None,
    local_buffer_size: int | None = None,
    enabled: bool | None = None,
) -> str:
    """Update a Mooncake endpoint's shared KV-cache store configuration.

    At least one optional setting must be supplied; the CLI merges supplied
    fields onto the endpoint's existing store block before reconciliation.
    ``cold_tier`` and ``offload`` are deprecated and change nothing on the
    pods; when either is given the result carries a ``warnings`` entry that
    says so.

    Args:
        endpoint_name: Endpoint whose store configuration should change.
        cold_tier: Deprecated, no effect on the pods: recorded as
            ``store.cold_tier_enabled`` (the pods' Mooncake store has no S3
            tier). ``True`` also enables the store. Removed in the next major
            release.
        offload: Deprecated, no effect on the pods: recorded as
            ``store.offload`` (``cpu``, ``disk`` or ``none``); the store is set
            up without offload. Removed in the next major release.
        global_segment_size: Global KV-cache segment size in bytes.
        local_buffer_size: Local KV-cache buffer size in bytes.
        enabled: Enable or disable the shared store itself.
    """
    if all(
        value is None
        for value in (cold_tier, offload, global_segment_size, local_buffer_size, enabled)
    ):
        raise ValueError("At least one Mooncake store setting must be supplied")

    args = ["inference", "configure-store", endpoint_name]
    if cold_tier is not None:
        args.append("--cold-tier" if cold_tier else "--no-cold-tier")
    if offload is not None:
        args += ["--offload", offload]
    if global_segment_size is not None:
        args += ["--global-segment-size", str(global_segment_size)]
    if local_buffer_size is not None:
        args += ["--local-buffer-size", str(local_buffer_size)]
    if enabled is not None:
        args.append("--enable-store" if enabled else "--disable-store")
    result = cli_runner._run_cli(*args)
    if cold_tier is None and offload is None:
        return result
    return _with_warning(result, STORE_SETTING_DEPRECATION)


@mcp.tool(tags={"safe", "inference"})
@audit_logged
def mooncake_topology_status(name: str) -> str:
    """Show a disaggregated endpoint's per-role topology status.

    Returns the endpoint record including its role-keyed region status, so
    the prefill and decode roles can be inspected per region.

    Args:
        name: Endpoint name.
    """
    return cli_runner._run_cli("inference", "status", name)


# Uploading host files to S3 is the same capability as upload_to_regional_bucket
# (both run RegionalBucketManager.upload against the regional bucket), so the
# tool sits behind the same flag and the same GCO_STORAGE_LOCAL_ROOT
# confinement and descriptor-backed snapshot.
if is_enabled(FLAG_MODEL_UPLOAD):

    @mcp.tool(tags={"data-upload", "inference", "local-filesystem"})
    @audit_logged
    async def populate_kv_cache(endpoint_name: str, local_path: str, region: str) -> str:
        """[gated by GCO_ENABLE_MODEL_UPLOAD] Deprecated: upload files no endpoint reads.

        `gco inference populate-kv` — uploads a local file or directory to the
        region's general-purpose bucket under ``mooncake-kv/<endpoint>/``.
        Nothing reads these objects: the pods' Mooncake store has no S3 tier,
        and an uploaded object is never a cache entry. The objects cost
        storage until deleted. The result carries a ``warnings`` entry that
        says so; the tool will be removed in the next major release.

        The source must resolve beneath ``GCO_STORAGE_LOCAL_ROOT``; relative
        paths are interpreted relative to that root, never relative to the MCP
        process working directory. The CLI receives a private hard-link
        snapshot built with descriptor-relative no-follow opens; descendant
        links, special files, hard links, and filesystem crossings fail closed.
        The upload may run for up to an hour.

        Args:
            endpoint_name: Endpoint whose ``mooncake-kv/`` prefix receives the data.
            local_path: Root-relative local file or directory to upload.
            region: Region whose general-purpose bucket receives the upload.
        """
        try:
            local_contract = resolve_local_path(
                local_path, require_exists=True, purpose="KV-cache upload"
            )
        except (OSError, ValueError) as exc:
            return json.dumps({"error": str(exc), "code": "local_data_path_rejected"})

        def _populate_from_staged_path() -> str:
            with stage_upload_path(local_contract) as staged:
                return cli_runner._run_cli(
                    "inference",
                    "populate-kv",
                    endpoint_name,
                    staged.argument,
                    "-r",
                    region,
                    timeout_seconds=cli_runner.TRANSFER_TIMEOUT_SECONDS,
                    pass_fds=(staged.directory_fd,),
                )

        try:
            # Stage inside the worker thread so a cancellation cannot unlink
            # the snapshot while the CLI is still reading it.
            result = await asyncio.to_thread(_populate_from_staged_path)
        except (OSError, ValueError) as exc:
            return json.dumps({"error": str(exc), "code": "local_data_path_rejected"})
        return _with_warning(result, POPULATE_KV_DEPRECATION)


if is_enabled(FLAG_DESTRUCTIVE_OPERATIONS):

    @mcp.tool(tags={"destructive", "inference"})
    @audit_logged
    async def delete_inference(name: str) -> str:
        """[gated by GCO_ENABLE_DESTRUCTIVE_OPERATIONS] destructive.

        Delete an inference endpoint. Cannot be undone — the endpoint, its
        DynamoDB record, and the underlying Kubernetes resources are removed.
        A disaggregated (split prefill/decode) endpoint is deleted the same
        way, including its per-role Deployments and proxy.

        Args:
            name: Endpoint name.
        """
        await _ctx_warning(f"Deleting inference endpoint {name!r} — this cannot be undone.")
        return await asyncio.to_thread(cli_runner._run_cli, "inference", "delete", name, "-y")


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def canary_deploy(name: str, image: str, weight: int = 10) -> str:
    """Start a canary deployment (A/B test a new image version).

    Args:
        name: Endpoint name.
        image: New image to canary.
        weight: Percentage of traffic to send to canary (1-99).
    """
    return cli_runner._run_cli("inference", "canary", name, "-i", image, "--weight", str(weight))


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def promote_canary(name: str) -> str:
    """Promote canary to primary (100% traffic to new version).

    Args:
        name: Endpoint name.
    """
    return cli_runner._run_cli("inference", "promote", name, "-y")


@mcp.tool(tags={"low-risk", "inference"})
@audit_logged
def rollback_canary(name: str) -> str:
    """Rollback canary (remove canary, 100% traffic to primary).

    Args:
        name: Endpoint name.
    """
    return cli_runner._run_cli("inference", "rollback", name, "-y")


@mcp.tool(tags={"safe", "inference"})
@audit_logged
def invoke_inference(
    name: str,
    prompt: str,
    max_tokens: int = 100,
    api_path: str | None = None,
    region: str | None = None,
) -> str:
    """Send a prompt to an inference endpoint and return the generated text.

    Automatically discovers the endpoint's ingress path, detects the serving
    framework (vLLM or SGLang), and routes the request through the API
    Gateway with SigV4 authentication. Triton takes tensors rather than a
    prompt, so a Triton endpoint is refused with the --path/--data form to use
    through the CLI.

    Use this for single-turn text completions. For multi-turn conversations
    with chat models, use chat_inference instead.

    Args:
        name: Endpoint name (e.g. my-llm).
        prompt: Text prompt to send to the model.
        max_tokens: Maximum tokens to generate (default: 100).
        api_path: Override the API sub-path, starting with ``/`` (default:
            auto-detect from framework). A ``.`` or ``..`` segment is refused.
        region: Target region for the request (default: the global
            endpoint, or a Region that runs the endpoint when it runs in only
            some Regions, as ``gco inference invoke`` chooses).

    This MCP tool intentionally returns one buffered string because the MCP
    runner has no incremental output contract. The API Gateway/Lambda route
    supports response streaming; use ``gco inference invoke --stream`` when
    token-by-token output is required.
    """
    rejected = cli_runner.reject_traversal_segments(api_path=api_path)
    if rejected is not None:
        return rejected
    args = ["inference", "invoke", name, "-p", prompt, "--max-tokens", str(max_tokens)]
    if api_path:
        args += ["--path", api_path]
    if region:
        args += ["-r", region]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "inference"})
@audit_logged
def chat_inference(
    name: str,
    messages: list[dict[str, str]],
    max_tokens: int = 256,
    temperature: float | None = None,
    region: str | None = None,
) -> str:
    """Send a multi-turn chat conversation to an inference endpoint.

    Sends an OpenAI-compatible /v1/chat/completions request. Works with
    vLLM, SGLang, and any OpenAI-compatible server.

    Each message in the list should have 'role' (system/user/assistant) and
    'content' keys.

    Args:
        name: Endpoint name (e.g. my-llm).
        messages: List of chat messages, e.g. [{"role": "user", "content": "Hello"}].
        max_tokens: Maximum tokens to generate (default: 256).
        temperature: Sampling temperature (optional, server default if omitted).
        region: Target region for the request.

    This MCP tool intentionally returns one buffered string because the MCP
    runner has no incremental output contract. The API Gateway/Lambda route
    supports response streaming; use ``gco inference invoke --stream`` when
    token-by-token output is required.
    """
    body: dict[str, Any] = {"messages": messages, "max_tokens": max_tokens}
    if temperature is not None:
        body["temperature"] = temperature
    data_str = json.dumps(body)
    args = ["inference", "invoke", name, "-d", data_str, "--path", "/v1/chat/completions"]
    if region:
        args += ["-r", region]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "inference"})
@audit_logged
def inference_health(name: str, region: str | None = None) -> str:
    """Check if an inference endpoint is healthy and ready to serve requests.

    Hits the endpoint's health check path and returns status and latency.
    Useful to verify readiness before sending inference requests.

    Args:
        name: Endpoint name.
        region: Target region to check (default: the global
            endpoint, or a Region that runs the endpoint when it runs in only
            some Regions, as ``gco inference invoke`` chooses).
    """
    args = ["inference", "health", name]
    if region:
        args += ["-r", region]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "inference"})
@audit_logged
def list_endpoint_models(name: str, region: str | None = None) -> str:
    """List models loaded on an inference endpoint.

    Queries the endpoint's /v1/models path (OpenAI-compatible) to discover
    which models are loaded, their context length, and other metadata.
    Works with vLLM and other OpenAI-compatible servers; SGLang reports its
    launcher's model identity, and Triton its /v2/models/stats inventory.

    Args:
        name: Endpoint name.
        region: Target region to query.
    """
    args = ["inference", "models", name]
    if region:
        args += ["-r", region]
    return cli_runner._run_cli(*args)
