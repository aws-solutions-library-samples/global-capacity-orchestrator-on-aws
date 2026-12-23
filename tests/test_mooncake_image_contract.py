"""Contract tests that exercise the *actual* Mooncake vLLM image.

These are integration-style tests: they run the real upstream image GCO
defaults disaggregated/store/both deploys to — the one pinned in
``cli.images._DISAGGREGATED_DEFAULT_IMAGE`` — instead of a fake. They exist to
catch the class of regressions that only surface against the real image and
bit us during live testing, so an image-version bump is validated by CI rather
than discovered in production:

1. **The proxy starts under the image's interpreter.** The image ships
   ``python3`` but no ``python`` on ``PATH``; launching the bundled
   prefill-decode router with the wrong interpreter crash-loops the proxy
   (``StartError: exec: "python": executable file not found in $PATH``). This
   test runs the router exactly as the pod does — ``python3
   /etc/pd-proxy/mooncake_pd_proxy.py`` against a read-only mount of the
   shipped script — and asserts it serves ``/healthz``. It also implicitly
   verifies the image still bundles ``fastapi``/``uvicorn``/``httpx2`` and
   that the script still parses and runs on the image's Python; a separate
   check imports ``httpx2``, the proxy's only HTTP client, so an image without
   it fails naming the package.

2. **The rendered store config is accepted by the image's loader.** The
   shared KV-cache store runs embedded in each vLLM pod, and embedded mode
   rejects ``global_segment_size == 0`` (``embedded mode requires
   global_segment_size > 0``). This test feeds the *real*
   ``render_mooncake_config`` output to the image's ``MooncakeStoreConfig``
   loader and asserts it parses — and, as a guard that the check has teeth,
   that an explicit zero segment is still rejected.

3. **The connector names GCO emits are registered.** GCO's
   ``--kv-transfer-config`` names ``MooncakeConnector`` /
   ``MooncakeStoreConnector`` / ``MultiConnector``; an upstream rename would
   silently break every Mooncake deploy. This test asserts every connector
   name GCO actually emits is present in the image's ``KVConnectorFactory``
   registry.

3a. **The image takes each endpoint's store ``cache_prefix``.** Every
   ``--kv-transfer-config`` GCO renders loads as the image's
   ``KVTransferConfig``, and the store worker's ``_resolve_cache_prefix``
   returns the endpoint's prefix verbatim for every store connector, the one
   inside ``both`` mode's ``MultiConnector`` included, so store endpoints
   sharing a Region's master keep their KV apart.

3b. **The store still has no S3, cold or offload tier GCO could wire.** The
   Mooncake cold tier and ``configure-store --offload`` are deprecated because
   the image's ``MooncakeStoreConfig`` has no field for such a tier and vLLM's
   Mooncake modules never turn on offload or name an S3 setting. A vLLM bump
   that adds such a field, or starts passing ``enable_ssd_offload``,
   ``ssd_offload_path`` or a ``MOONCAKE_S3*`` setting, fails here so the
   deprecation is revisited.

4. **Every vLLM path the inference proxy forwards is served by the image.**
   The proxy's POST allowlist (``/v1/completions``, ``/v1/chat/completions``,
   ``/v1/embeddings``, ``/v1/responses``, the structured decisions API
   ``/v1/systemone`` and the OpenAI Decisions API ``/v1/decisions``) is read
   from its source and each path must be a POST route of one of the image's
   API routers; both decision APIs must be registered unconditionally and
   have read strategies for the models GCO documents (``LiquidAI/d1-3B`` and
   the Qwen3 family) under ``--logprobs-mode raw_logprobs``.

Running these:

- The suite is gated behind ``GCO_MOONCAKE_IMAGE_TEST=1`` so it never runs in
  the normal unit job (which has no business pulling a ~9 GB image). The
  dedicated ``mooncake-image`` workflow sets it.
- The container runtime defaults to ``docker`` but can be overridden with
  ``GCO_CONTAINER_RUNTIME`` (e.g. ``finch``, ``podman``) for local runs.
- The image reference is read from ``cli.images`` at run time, so the test
  always validates whatever version GCO currently defaults to — bump the
  constant and CI validates the new image.
"""

from __future__ import annotations

import ast
import http.client
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

# --------------------------------------------------------------------------
# Gating + configuration
# --------------------------------------------------------------------------

_ENABLED = os.environ.get("GCO_MOONCAKE_IMAGE_TEST") == "1"
_RUNTIME = os.environ.get("GCO_CONTAINER_RUNTIME", "docker")

# Skip the whole module unless explicitly enabled. The module is still imported
# during collection, so everything above the test bodies must import without
# the inference-monitor / CDK extras — heavier imports (cli.images,
# gco.services.inference_monitor) are deferred into the fixtures/tests, which
# only execute when the suite is enabled (i.e. in the dedicated CI job that
# installs those extras and pulls the image).
pytestmark = [
    pytest.mark.mooncake_image,
    pytest.mark.skipif(
        not _ENABLED,
        reason=(
            "Mooncake image contract test is opt-in: set GCO_MOONCAKE_IMAGE_TEST=1 "
            "(it pulls and runs the ~9GB vLLM image). Runs in the 'mooncake-image' "
            "CI workflow."
        ),
    ),
]

# Proxy container layout, mirrored from gco.services.inference_monitor so the
# test runs the script from the exact path the pod uses. Imported lazily in a
# fixture rather than at module scope to keep collection light.
_PROXY_MOUNT_DIR = "/etc/pd-proxy"
_PROXY_SCRIPT_FILENAME = "mooncake_pd_proxy.py"
_PROXY_CONTAINER_PORT = 8000

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PROXY_SCRIPT = _REPO_ROOT / "gco" / "services" / _PROXY_SCRIPT_FILENAME


# --------------------------------------------------------------------------
# Container-runtime helpers
# --------------------------------------------------------------------------


def _run(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    """Run ``<runtime> <args...>`` capturing text output (no raise)."""
    return subprocess.run(
        [_RUNTIME, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _runtime_available() -> bool:
    try:
        return _run(["version"], timeout=30).returncode == 0
    except FileNotFoundError, subprocess.SubprocessError:
        return False


def _free_port() -> int:
    """Reserve an ephemeral localhost port for the proxy port-mapping."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def image() -> str:
    """Resolve the GCO default Mooncake image and ensure it is present locally.

    The reference comes from ``cli.images`` so the test tracks whatever version
    GCO defaults to. If the runtime can't see the image yet it is pulled (the
    dedicated CI job pulls it in a prior step; this keeps local runs
    self-contained).
    """
    if not _runtime_available():
        pytest.skip(f"container runtime {_RUNTIME!r} not available")

    from cli.images import _DISAGGREGATED_DEFAULT_IMAGE  # lazy: keep collection light

    ref = _DISAGGREGATED_DEFAULT_IMAGE
    if _run(["image", "inspect", ref], timeout=60).returncode != 0:
        # Not present — pull it (large; allow plenty of time).
        pulled = _run(["pull", ref], timeout=1800)
        if pulled.returncode != 0:
            pytest.fail(f"failed to pull {ref}:\n{pulled.stdout}\n{pulled.stderr}")
    return ref


def _python_in_image(
    image_ref: str, code: str, *, mounts: list[str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a one-shot ``python3 -c <code>`` inside the image.

    The image's ENTRYPOINT is ``["vllm", "serve"]``, so ``--entrypoint python3``
    is required to run the interpreter directly — this mirrors how the
    Kubernetes ``command:`` field overrides the image ENTRYPOINT in production.
    """
    args = ["run", "--rm", "--entrypoint", "python3"]
    for m in mounts or []:
        args += ["-v", m]
    args += [image_ref, "-c", code]
    return _run(args, timeout=300)


# --------------------------------------------------------------------------
# 1. The proxy starts under python3 and serves /healthz
# --------------------------------------------------------------------------


def test_image_ships_httpx2_for_the_proxy(image: str) -> None:
    """The proxy's only HTTP client is ``httpx2``; vLLM requires it through the MCP SDK 2."""
    result = _python_in_image(image, "import httpx2")
    assert result.returncode == 0, (
        f"{image} does not ship httpx2, so the PD proxy stops at start:\n{result.stderr}"
    )


def test_proxy_starts_and_serves_health(image: str) -> None:
    """The bundled PD router runs under the image's python3 and serves health.

    Reproduces the production launch (``python3 /etc/pd-proxy/<script>`` over a
    read-only mount of the shipped script) so a missing ``python3``, a dropped
    ``fastapi``/``uvicorn``/``httpx2`` dependency, syntax the image's Python
    cannot parse, or a script/app-construction break fails here instead of
    crash-looping the proxy pod.
    """
    assert _PROXY_SCRIPT.is_file(), f"proxy script not found at {_PROXY_SCRIPT}"

    port = _free_port()
    name = f"gco-mooncake-proxy-ci-{os.getpid()}-{port}"
    started = _run(
        [
            "run",
            "-d",
            "--name",
            name,
            # The image ENTRYPOINT is ["vllm", "serve"]; override it with the
            # interpreter exactly as the pod's `command:` does in production.
            "--entrypoint",
            "python3",
            "-p",
            f"127.0.0.1:{port}:{_PROXY_CONTAINER_PORT}",
            "-v",
            f"{_PROXY_SCRIPT.parent}:{_PROXY_MOUNT_DIR}:ro",
            "-e",
            f"PD_PROXY_PORT={_PROXY_CONTAINER_PORT}",
            # The pod binds loopback behind its TLS sidecar; a published
            # container port needs the all-interfaces listener instead.
            "-e",
            "PD_PROXY_HOST=0.0.0.0",
            "-e",
            "PD_PROXY_PREFILL_URL=http://prefill.invalid:8000",
            "-e",
            "PD_PROXY_DECODE_URL=http://decode.invalid:8000",
            "-e",
            "ADMIN_API_KEY=ci-test",
            image,
            f"{_PROXY_MOUNT_DIR}/{_PROXY_SCRIPT_FILENAME}",
        ],
        timeout=120,
    )
    assert started.returncode == 0, f"failed to start proxy container:\n{started.stderr}"

    try:
        deadline = time.monotonic() + 90
        last_err: str = ""
        body: str | None = None
        while time.monotonic() < deadline:
            # If the container exited (e.g. StartError / import failure), fail
            # fast with its logs rather than waiting out the full deadline.
            state = _run(["inspect", "-f", "{{.State.Running}}", name], timeout=30).stdout.strip()
            if state == "false":
                logs = _run(["logs", name], timeout=30)
                pytest.fail(
                    "proxy container exited before serving /healthz "
                    f"(python3 launch failed?):\n{logs.stdout}\n{logs.stderr}"
                )
            # HTTP-only health probe (http.client, not urllib): the URL is a
            # fixed localhost path on a locally-allocated port, and http.client
            # can't be coerced into a file:// read the way urllib can.
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/healthz")
                    resp = conn.getresponse()
                    if resp.status == 200:
                        body = resp.read().decode()
                        break
                finally:
                    conn.close()
            except (http.client.HTTPException, ConnectionError, OSError) as exc:
                last_err = str(exc)
            time.sleep(2)

        if body is None:
            logs = _run(["logs", name], timeout=30)
            pytest.fail(
                f"proxy did not serve /healthz within the deadline (last error: {last_err}):"
                f"\n{logs.stdout}\n{logs.stderr}"
            )
        assert json.loads(body) == {"status": "ok"}
    finally:
        _run(["rm", "-f", name], timeout=60)


# --------------------------------------------------------------------------
# 2. The rendered store config is accepted by the image's loader
# --------------------------------------------------------------------------


def _render_store_config(overrides: dict[str, object] | None = None) -> dict[str, object]:
    """Render a store-mode mooncake.json with GCO's real renderer."""
    from gco.services.inference_monitor import render_mooncake_config  # lazy import

    store: dict[str, object] = {"enabled": True}
    if overrides:
        store.update(overrides)
    region_services = {
        "metadata_server": "http://mooncake-master:8080/metadata",
        "master_server_address": "mooncake-master:50051",
    }
    return render_mooncake_config({"store": store}, region_services)


def test_store_config_accepted_by_image(image: str, tmp_path: Path) -> None:
    """The image's ``MooncakeStoreConfig`` accepts GCO's rendered store config.

    Catches both a regression in the rendered ``global_segment_size`` default
    (the embedded store rejects ``0``) and an upstream schema change that would
    make the rendered file unparseable.
    """
    cfg = _render_store_config()
    # Sanity: the renderer must not emit a zero segment for an embedded store.
    assert cfg["global_segment_size"] not in ("0", 0)
    (tmp_path / "mooncake.json").write_text(json.dumps(cfg), encoding="utf-8")

    loader = (
        "from vllm.distributed.kv_transfer.kv_connector.v1.mooncake_store.worker "
        "import MooncakeStoreConfig; "
        "MooncakeStoreConfig.from_file('/cfg/mooncake.json'); "
        "print('STORE_CONFIG_OK')"
    )
    result = _python_in_image(image, loader, mounts=[f"{tmp_path}:/cfg:ro"])
    assert result.returncode == 0 and "STORE_CONFIG_OK" in result.stdout, (
        f"image rejected GCO-rendered store config:\n{result.stdout}\n{result.stderr}"
    )


def test_zero_global_segment_size_is_rejected_by_image(image: str, tmp_path: Path) -> None:
    """Guard: a zero ``global_segment_size`` is rejected by the image's loader.

    This is the exact failure the rendered-default fix avoids; asserting the
    image still rejects it proves the positive test above has teeth — if a
    future image silently accepted ``0`` the default wouldn't matter, and we'd
    want to know the contract changed.
    """
    cfg = _render_store_config({"global_segment_size": "0"})
    (tmp_path / "mooncake.json").write_text(json.dumps(cfg), encoding="utf-8")

    loader = (
        "from vllm.distributed.kv_transfer.kv_connector.v1.mooncake_store.worker "
        "import MooncakeStoreConfig; "
        "MooncakeStoreConfig.from_file('/cfg/mooncake.json')"
    )
    result = _python_in_image(image, loader, mounts=[f"{tmp_path}:/cfg:ro"])
    assert result.returncode != 0, (
        "expected the image to reject global_segment_size=0 for the embedded "
        f"store, but it succeeded:\n{result.stdout}\n{result.stderr}"
    )


# --------------------------------------------------------------------------
# 3. The connector names GCO emits are registered in the image
# --------------------------------------------------------------------------


#: Every (mode, role) pair GCO renders a ``--kv-transfer-config`` for.
_MODE_ROLE_PAIRS = (
    ({"mode": "disaggregated"}, "prefill"),
    ({"mode": "disaggregated"}, "decode"),
    ({"mode": "store"}, "single"),
    ({"mode": "both"}, "prefill"),
    ({"mode": "both"}, "decode"),
)


def _gco_connector_names() -> set[str]:
    """Every connector name GCO emits across its supported (mode, role) pairs."""
    from gco.services.inference_monitor import build_kv_transfer_config  # lazy import

    names: set[str] = set()
    for mooncake, role in _MODE_ROLE_PAIRS:
        cfg = json.loads(build_kv_transfer_config(mooncake, role, endpoint_name="chat"))
        names.add(cfg["kv_connector"])
        for sub in cfg.get("kv_connector_extra_config", {}).get("connectors", []):
            names.add(sub["kv_connector"])
    return names


def test_connector_names_registered_in_image(image: str) -> None:
    """Every connector GCO names is registered in the image's factory.

    An upstream rename/removal of ``MooncakeConnector`` /
    ``MooncakeStoreConnector`` / ``MultiConnector`` would make GCO's
    ``--kv-transfer-config`` reference a connector vLLM no longer knows,
    breaking deploys; this fails CI on the image bump instead.
    """
    expected = _gco_connector_names()
    # Guards against the helper silently returning nothing.
    assert {"MooncakeConnector", "MooncakeStoreConnector", "MultiConnector"} <= expected

    probe = (
        "from vllm.distributed.kv_transfer.kv_connector.factory "
        "import KVConnectorFactory as K; "
        "import json; "
        "print('REGISTRY=' + json.dumps(sorted(getattr(K, '_registry', {}).keys())))"
    )
    result = _python_in_image(image, probe)
    assert result.returncode == 0, f"failed to read connector registry:\n{result.stderr}"

    line = next((ln for ln in result.stdout.splitlines() if ln.startswith("REGISTRY=")), None)
    assert line is not None, f"connector registry probe produced no output:\n{result.stdout}"
    registered = set(json.loads(line[len("REGISTRY=") :]))
    assert registered, "image reported an empty connector registry"

    missing = expected - registered
    assert not missing, (
        f"connectors GCO emits are not registered in {image}: {sorted(missing)}. "
        f"Registered: {sorted(registered)}"
    )


# --------------------------------------------------------------------------
# 3a. The image takes each endpoint's store cache_prefix
# --------------------------------------------------------------------------

#: Loads every rendered ``--kv-transfer-config`` (one JSON list mounted at
#: ``/cfg/kv.json``) the way vLLM does and prints the ``cache_prefix`` the
#: store worker resolves for each ``MooncakeStoreConnector`` in it.
_CACHE_PREFIX_PROBE = """
import json, types
from vllm.config.kv_transfer import KVTransferConfig
from vllm.distributed.kv_transfer.kv_connector.v1.mooncake_store.worker import (
    _resolve_cache_prefix,
)
resolved = []
for rendered in json.load(open("/cfg/kv.json")):
    loaded = KVTransferConfig(**rendered)
    chain = loaded.kv_connector_extra_config.get("connectors", [rendered])
    for child in chain:
        if child["kv_connector"] == "MooncakeStoreConnector":
            store = KVTransferConfig(**child)
            resolved.append(_resolve_cache_prefix(types.SimpleNamespace(kv_transfer_config=store)))
print("PREFIXES=" + json.dumps(resolved))
"""


def test_image_takes_each_endpoints_store_cache_prefix(image: str, tmp_path: Path) -> None:
    """The image's store worker uses GCO's per-endpoint ``cache_prefix`` verbatim.

    Two endpoints in every mode and role GCO renders: each store connector
    (store mode's own, and the one inside ``both`` mode's ``MultiConnector``
    for prefill and decode) resolves to its endpoint's prefix, so the roles of
    one endpoint share entries and the two endpoints never do. A vLLM that
    rejects the key, renames the resolver or changes what a literal prefix
    resolves to fails here.
    """
    from gco.services.inference_monitor import build_kv_transfer_config  # lazy import
    from gco.services.inference_monitor_mooncake_config import (  # lazy import
        mooncake_store_cache_prefix,
    )

    endpoints = ("team-a-chat", "team-b-chat")
    rendered = [
        json.loads(build_kv_transfer_config(mooncake, role, endpoint_name=name))
        for name in endpoints
        for mooncake, role in _MODE_ROLE_PAIRS
    ]
    (tmp_path / "kv.json").write_text(json.dumps(rendered), encoding="utf-8")

    result = _python_in_image(image, _CACHE_PREFIX_PROBE, mounts=[f"{tmp_path}:/cfg:ro"])
    assert result.returncode == 0, f"cache_prefix probe failed:\n{result.stderr[-4000:]}"

    # Per endpoint: store (single), then both's prefill and decode.
    expected = [mooncake_store_cache_prefix(name) for name in endpoints for _ in range(3)]
    assert _probe_line(result.stdout, "PREFIXES=") == expected
    assert len(set(expected)) == len(endpoints)


# --------------------------------------------------------------------------
# 3b. The store still has no S3, cold or offload tier GCO could wire
# --------------------------------------------------------------------------

#: ``MooncakeStoreConfig``'s fields at vLLM v0.35.0
#: (``vllm/distributed/mooncake_store.py``). ``enable_offload`` only sizes a
#: staging buffer in the store worker; the embedded store is set up without
#: offload.
_KNOWN_STORE_CONFIG_FIELDS = frozenset(
    {
        "metadata_server",
        "master_server_address",
        "protocol",
        "device_name",
        "mode",
        "global_segment_size",
        "local_buffer_size",
        "enable_offload",
        "tenant_id",
        "device_name_per_gpu",
    }
)

#: A new field name that looks like an object-store, cold or offload tier.
_TIER_FIELD = re.compile(r"s3|cold|tier|bucket|object|backend|storage|ssd|disk|offload_", re.I)

#: Text whose appearance in vLLM's Mooncake modules means vLLM wires a tier the
#: cold tier or ``--offload`` could map to (none appears at v0.35.0).
_TIER_WIRING = (
    "enable_ssd_offload",
    "ssd_offload_path",
    "MOONCAKE_S3",
    "MOONCAKE_OFFLOAD_STORAGE_BACKEND",
    "cold_tier",
)

_STORE_TIER_PROBE = f"""
import dataclasses, inspect, json, pathlib
import vllm.distributed.mooncake_store as store_config
import vllm.distributed.kv_transfer.kv_connector.v1.mooncake as connectors
import vllm.distributed.kv_transfer.kv_connector.v1.mooncake_store as store_connector
from vllm.distributed.kv_transfer.kv_connector.v1.mooncake_store.worker import (
    MooncakeStoreConfig,
)
sources = [pathlib.Path(inspect.getfile(store_config))]
for package in (connectors, store_connector):
    sources += sorted(pathlib.Path(package.__path__[0]).rglob("*.py"))
wiring = {{}}
for path in sources:
    found = [text for text in {_TIER_WIRING!r} if text in path.read_text()]
    if found:
        wiring[str(path)] = found
print("FIELDS=" + json.dumps(sorted(field.name for field in dataclasses.fields(MooncakeStoreConfig))))
print("WIRING=" + json.dumps(wiring))
print("SOURCES=" + json.dumps(len(sources)))
"""


def test_store_has_no_tier_the_deprecated_settings_could_use(image: str) -> None:
    """A vLLM bump that grows an S3, cold or offload tier fails and prompts a revisit.

    The deprecation of ``--mooncake-cold-tier``, ``configure-store
    --cold-tier``/``--offload`` and ``populate-kv`` rests on the image's store
    having no such tier: ``MooncakeStoreConfig`` has no field for it and
    vLLM's Mooncake modules never pass ``enable_ssd_offload`` or an S3
    setting. When this fails, read the new field or call upstream and decide
    whether the settings can be wired (and the deprecation lifted) before
    adding the field to the known set.
    """
    result = _python_in_image(image, _STORE_TIER_PROBE)
    assert result.returncode == 0, f"store tier probe failed:\n{result.stderr[-4000:]}"

    fields = set(_probe_line(result.stdout, "FIELDS="))
    # Guards against a probe that read nothing.
    assert {"metadata_server", "master_server_address", "global_segment_size"} <= fields
    assert _probe_line(result.stdout, "SOURCES=") > 1
    new_tier_fields = sorted(
        name for name in fields - _KNOWN_STORE_CONFIG_FIELDS if _TIER_FIELD.search(name)
    )
    assert not new_tier_fields, (
        f"{image}'s MooncakeStoreConfig gained {new_tier_fields}: revisit the deprecated "
        "Mooncake cold tier and configure-store --offload (docs/INFERENCE.md) before adding "
        "them to _KNOWN_STORE_CONFIG_FIELDS"
    )
    wiring = _probe_line(result.stdout, "WIRING=")
    assert not wiring, (
        f"vLLM's Mooncake modules in {image} now name {wiring}: revisit the deprecated "
        "Mooncake cold tier and configure-store --offload (docs/INFERENCE.md)"
    )


# --------------------------------------------------------------------------
# 4. Every vLLM serving path the inference proxy exposes is served by the image
# --------------------------------------------------------------------------

#: The OpenAI-compatible and decision POST paths GCO's authenticated
#: inference proxy forwards to a vLLM endpoint.
_VLLM_POST_PATHS = (
    "/v1/completions",
    "/v1/chat/completions",
    "/v1/embeddings",
    "/v1/responses",
    "/v1/systemone",
    "/v1/decisions",
)


def _proxy_generation_pattern() -> re.Pattern[str]:
    """The proxy's POST allowlist, read from its source without importing FastAPI."""
    source = (_REPO_ROOT / "gco" / "services" / "api_routes" / "inference_proxy.py").read_text(
        encoding="utf-8"
    )
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "_V1_GENERATION_RE"
                for target in node.targets
            )
            and isinstance(node.value, ast.Call)
            and node.value.args
            and isinstance(node.value.args[0], ast.Constant)
        ):
            return re.compile(str(node.value.args[0].value))
    raise AssertionError("inference_proxy._V1_GENERATION_RE not found")


_ROUTE_PROBE = """
import importlib, inspect, json, pkgutil
import vllm.entrypoints as root
routes = {}
for info in pkgutil.walk_packages(root.__path__, root.__name__ + ".", onerror=lambda _: None):
    if not info.name.endswith(".api_router"):
        continue
    try:
        module = importlib.import_module(info.name)
    except Exception:
        continue
    router = getattr(module, "router", None)
    for route in getattr(router, "routes", []) or []:
        path = getattr(route, "path", None)
        if path:
            routes.setdefault(path, set()).update(getattr(route, "methods", None) or ())
from vllm.entrypoints.launchers.api_server import routers
from vllm.entrypoints.openai.decisions import strategies
print("ROUTES=" + json.dumps({p: sorted(m) for p, m in routes.items()}))
registration = inspect.getsource(routers.register_api_routers)
print("DECISIONS=" + json.dumps({
    "registered": "register_structured_decisions_api_router" in registration,
    "openai_registered": "register_decisions_api_router" in registration,
    "architectures": sorted(strategies.READ_STRATEGIES),
    "logprobs_modes": sorted(strategies.LOGPROBS_MODES),
}))
"""


def _probe_line(stdout: str, prefix: str) -> Any:
    line = next((ln for ln in stdout.splitlines() if ln.startswith(prefix)), None)
    assert line is not None, f"image probe printed no {prefix!r} line:\n{stdout}"
    return json.loads(line[len(prefix) :])


@pytest.fixture(scope="session")
def image_routes(image: str) -> tuple[dict[str, list[str]], dict[str, Any]]:
    """The image's API routes and structured-decision registration, probed once."""
    result = _python_in_image(image, _ROUTE_PROBE)
    assert result.returncode == 0, f"route probe failed:\n{result.stderr[-4000:]}"
    return _probe_line(result.stdout, "ROUTES="), _probe_line(result.stdout, "DECISIONS=")


def test_every_proxied_vllm_post_path_is_served_by_image(
    image: str, image_routes: tuple[dict[str, list[str]], dict[str, Any]]
) -> None:
    """The proxy allowlist and the pinned image agree on the serving paths.

    A path the proxy forwards but the image no longer serves would turn into a
    model-side 404; a renamed upstream route would be unreachable through GCO.
    Both fail here on the image bump instead of in a live run.
    """
    pattern = _proxy_generation_pattern()
    routes, _ = image_routes
    for path in _VLLM_POST_PATHS:
        assert pattern.fullmatch(path.lstrip("/")), f"inference proxy does not expose POST {path}"
        assert "POST" in routes.get(path, []), (
            f"{image} serves no POST {path}; routes: {sorted(routes)}"
        )


def test_structured_decisions_are_registered_for_gco_models(
    image: str, image_routes: tuple[dict[str, list[str]], dict[str, Any]]
) -> None:
    """Both decision APIs are always registered and serve the models GCO documents.

    ``/v1/systemone`` and ``/v1/decisions`` share the read strategies.
    docs/INFERENCE.md deploys ``LiquidAI/d1-3B`` (``Lfm2VlForConditionalGeneration``)
    and the live release validation's vLLM leg uses a Qwen3 model
    (``Qwen3ForCausalLM``), both with ``--logprobs-mode raw_logprobs``.
    """
    _, decisions = image_routes
    assert decisions["registered"] is True, "the API server no longer registers /v1/systemone"
    assert decisions["openai_registered"] is True, (
        "the API server no longer registers /v1/decisions"
    )
    assert {"Lfm2VlForConditionalGeneration", "Qwen3ForCausalLM"} <= set(
        decisions["architectures"]
    ), decisions["architectures"]
    assert "raw_logprobs" in decisions["logprobs_modes"], decisions["logprobs_modes"]
