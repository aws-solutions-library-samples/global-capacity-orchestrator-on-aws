"""Shared plumbing for the in-cluster web UIs GCO reaches through kubectl.

``gco gitops`` (Argo CD) and ``gco crossplane`` (the Crossview dashboard) sit
on the same three steps ``gco monitoring open`` takes for Grafana — reach the
(private by default) EKS API through :func:`cli.cluster_tunnel.open_api_server_tunnel`,
``kubectl port-forward`` a ClusterIP Service to localhost, and point a browser
or a headless Playwright page at it — plus two reads they need around it: a
key out of a Kubernetes Secret (the Argo CD admin password) and the pinned
chart entry from ``lambda/helm-installer/charts.yaml`` (for ``status``).
:func:`exec_port_forward` is the foreground forward all four ``open``-style
commands (``monitoring open``, ``costs dashboard``, ``gitops open``,
``crossplane open``) share, so none announces a URL before kubectl listens.

Everything here is list-form subprocess calls and pure helpers, so the command
modules stay thin and the tests can drive them with fakes. Playwright is
imported lazily so the CLI loads without the rendering extra installed.
"""

from __future__ import annotations

import base64
import json
import re
import socket
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, cast

import click
import yaml

from gco.cdk_json_paths import working_directory_cdk_json

from .kubectl_helpers import kubectl_context_flags

#: Viewport for UI captures (matches the monitoring screenshots).
VIEWPORT_WIDTH = 1600
VIEWPORT_HEIGHT = 900

#: How long a capture waits after navigation for single-page apps that poll
#: (network-idle never comes), mirroring the Grafana captures.
RENDER_WAIT_MS = 5000

#: How long a background port-forward may take to accept connections.
PORT_FORWARD_READY_TIMEOUT_SECONDS = 30.0

#: How long a foreground port-forward may take to report its listener. kubectl
#: gives up on an unreachable API server by itself well inside this.
FOREGROUND_PORT_FORWARD_READY_TIMEOUT_SECONDS = 120.0

#: kubectl prints one of these per local address it binds, once the API server
#: has accepted the port-forward (client-go tools/portforward).
_FORWARDING_LINE = re.compile(r"^Forwarding from \S+:(?P<port>\d+) -> \d+")
#: The same line for kubectl's IPv4 listener, the address the background
#: forward's callers connect to.
_IPV4_FORWARDING_LINE = re.compile(r"^Forwarding from 127\.0\.0\.1:(?P<port>\d+) -> \d+")
#: kubectl output lines kept to explain a background forward that failed.
_ERROR_TAIL_LINES = 20

#: How often the foreground readiness wait re-checks kubectl (it stays
#: responsive to Ctrl-C between checks).
_READY_POLL_SECONDS = 0.2

#: How long the output relay may take to drain once kubectl has exited.
_RELAY_DRAIN_SECONDS = 2.0

#: Default self-terminate backstop for an ``--via-ssm auto`` bastion (mirrors
#: ``cli.ephemeral_bastion.DEFAULT_TTL_MINUTES``; kept literal so importing
#: this module stays cheap).
DEFAULT_BASTION_TTL_MINUTES = 120

_INSTALL_HINT = (
    "Playwright is not installed. Install the rendering extra and its browser: "
    "pip install 'gco[diagrams]' && playwright install chromium"
)

_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")

#: ``--region`` help shared by the cluster-access commands
#: (:func:`cli.cluster_tunnel.resolve_region` applies the order).
_REGION_HELP = (
    "Cluster region (defaults to the CLI's default region: the global -r, "
    "GCO_DEFAULT_REGION or the config file, else the first cdk.json regional entry)."
)

#: charts.yaml as shipped next to this package in a source checkout.
CHARTS_YAML = Path(__file__).resolve().parents[1] / "lambda" / "helm-installer" / "charts.yaml"

#: The kubectl-applier manifest directory in a source checkout.
MANIFESTS_DIR = (
    Path(__file__).resolve().parents[1] / "lambda" / "kubectl-applier-simple" / "manifests"
)


def load_cdk_context(cdk_json_path: Path | None = None) -> dict[str, Any]:
    """The ``context`` object of cdk.json (the working directory's by default).

    Raises ``RuntimeError`` when cdk.json is missing or is not JSON; a
    document without a ``context`` object reads as ``{}``.
    """
    path = working_directory_cdk_json(cdk_json_path)
    if not path.exists():
        raise RuntimeError(f"cdk.json not found at {path}")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"cdk.json at {path} is not valid JSON: {exc}") from exc
    context = document.get("context") if isinstance(document, dict) else None
    return context if isinstance(context, dict) else {}


def regional_regions(context: Mapping[str, Any]) -> list[str]:
    """``deployment_regions.regional`` from a cdk.json context (``[]`` when absent)."""
    regions = context.get("deployment_regions")
    regional = regions.get("regional") if isinstance(regions, Mapping) else None
    return [str(region) for region in regional] if isinstance(regional, list) else []


def chart_entry(name: str, charts_yaml: Path | None = None) -> dict[str, Any] | None:
    """The pinned ``charts.yaml`` entry (chart, version, namespace), or ``None``.

    ``None`` when the file is not there (an installed CLI without the source
    tree) or has no such chart; status commands then just omit the pin.
    """
    path = charts_yaml or CHARTS_YAML
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError, yaml.YAMLError:
        return None
    charts = document.get("charts") if isinstance(document, dict) else None
    entry = charts.get(name) if isinstance(charts, dict) else None
    if not isinstance(entry, dict):
        return None
    return {
        "name": name,
        "chart": str(entry.get("chart") or name),
        "version": str(entry.get("version") or ""),
        "namespace": str(entry.get("namespace") or ""),
        "repo_url": str(entry.get("repo_url") or ""),
    }


def manifest_documents(filename: str, manifests_dir: Path | None = None) -> list[dict[str, Any]]:
    """Parse one shipped kubectl-applier manifest (``[]`` when it is not there).

    ``{{TOKEN}}`` placeholders are left in place; callers read only fields
    that never carry one (kinds, names, pinned package references).
    """
    path = (manifests_dir or MANIFESTS_DIR) / filename
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    # Structural tokens are bare (not quoted) and are not YAML on their own.
    text = re.sub(r"(?<![\"'])\{\{[A-Z0-9_]+\}\}", "null", text)
    return [doc for doc in yaml.safe_load_all(text) if isinstance(doc, dict)]


def kubectl_server_flags(server: str | None, tls_server_name: str | None) -> list[str]:
    """``--server`` / ``--tls-server-name`` for a tunnelled API endpoint (or nothing)."""
    flags: list[str] = []
    if server is not None:
        if not server.startswith("https://"):
            raise ValueError(f"Invalid --server {server!r}: must start with https://")
        flags += ["--server", server]
    if tls_server_name is not None:
        if not re.fullmatch(r"[a-zA-Z0-9.\-]{1,255}", tls_server_name):
            raise ValueError(f"Invalid --tls-server-name {tls_server_name!r}")
        flags += ["--tls-server-name", tls_server_name]
    return flags


def read_secret_key(
    namespace: str,
    name: str,
    key: str,
    *,
    server: str | None = None,
    tls_server_name: str | None = None,
    context: str | None = None,
) -> str:
    """Decode one key of a Kubernetes Secret through kubectl.

    ``context`` is the kubeconfig context
    :func:`cli.kubectl_helpers.update_kubeconfig` returned for the cluster.
    Raises ``RuntimeError`` naming the Secret when kubectl is missing, the
    read fails, or the key is absent (the message never carries the value).
    """
    for label, value in (("namespace", namespace), ("Secret name", name)):
        if not _NAME_RE.fullmatch(value):
            raise ValueError(f"Invalid {label} {value!r}")
    cmd = [
        "kubectl",
        "get",
        "secret",
        name,
        "-n",
        namespace,
        "-o",
        "json",
        *kubectl_server_flags(server, tls_server_name),
        *kubectl_context_flags(context),
    ]
    try:
        result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - validated argv, list form, no shell=True
            cmd, capture_output=True, text=True, check=False, timeout=60
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "kubectl not found. Install kubectl and ensure it's on your PATH."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Timed out reading Secret {namespace}/{name}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise RuntimeError(f"Failed to read Secret {namespace}/{name}: {detail}")
    data = (json.loads(result.stdout or "{}").get("data")) or {}
    if key not in data:
        raise RuntimeError(f"Secret {namespace}/{name} has no {key!r} key")
    return base64.b64decode(data[key]).decode("utf-8")


def require_free_local_port(port: int) -> None:
    """Raise ``RuntimeError`` when something already accepts connections on 127.0.0.1:``port``."""
    try:
        connection = socket.create_connection(("127.0.0.1", port), timeout=1.0)
    except OSError:
        return
    connection.close()
    raise RuntimeError(
        f"Another process already listens on 127.0.0.1:{port}; stop it or pass a free --local-port."
    )


def _drain_port_forward_output(
    stream: Iterable[bytes], local_port: int, ready: threading.Event, tail: deque[str]
) -> None:
    """Read kubectl's output to EOF, setting ``ready`` at its IPv4 listener on ``local_port``."""
    for raw in stream:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        tail.append(line)
        match = _IPV4_FORWARDING_LINE.match(line)
        if match is not None and int(match.group("port")) == local_port:
            ready.set()


@contextmanager
def background_port_forward(
    cmd: Sequence[str],
    local_port: int,
    *,
    timeout: float = PORT_FORWARD_READY_TIMEOUT_SECONDS,
) -> Iterator[subprocess.Popen[bytes]]:
    """Run a validated ``kubectl port-forward`` argv in the background until exit.

    Refuses a port another process already listens on, then yields once
    kubectl reports its own listener on ``127.0.0.1:local_port``. kubectl
    prints that line only after its listen there succeeded, so a caller that
    connects to ``http://127.0.0.1:<port>`` (not ``localhost``, which can
    resolve to another process on ``::1``) reaches kubectl. A port that merely
    accepts connections proves nothing: the screenshot commands sent the Argo
    CD admin password to whatever listened there. kubectl's output is drained
    for the forward's whole life. The process is always terminated (killed
    after a short grace period) on the way out.
    """
    require_free_local_port(local_port)
    process = subprocess.Popen(  # nosemgrep: dangerous-subprocess-use-audit - argv built by build_port_forward_command; list form, no shell=True
        list(cmd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    ready = threading.Event()
    tail: deque[str] = deque(maxlen=_ERROR_TAIL_LINES)
    reader = threading.Thread(
        target=_drain_port_forward_output,
        args=(cast(IO[bytes], process.stdout), local_port, ready, tail),
        name="kubectl-port-forward-output",
        daemon=True,
    )
    reader.start()
    try:
        deadline = time.monotonic() + timeout
        while not ready.wait(_READY_POLL_SECONDS):
            if process.poll() is not None:
                # The listener line may still be in flight from the reader.
                reader.join(_RELAY_DRAIN_SECONDS)
                if ready.is_set():
                    break
                detail = " ".join(line for line in tail if line.strip())
                raise RuntimeError(
                    f"kubectl port-forward exited before 127.0.0.1:{local_port} was ready: "
                    f"{detail or f'exit code {process.returncode}'}"
                )
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"kubectl port-forward did not report a listener on 127.0.0.1:{local_port} "
                    f"within {timeout:g}s"
                )
        yield process
    finally:
        _stop_process(process)
        reader.join(_RELAY_DRAIN_SECONDS)


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    """Terminate ``process`` if it still runs, killing it after a short grace period."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def capture_page(
    url: str,
    output: Path,
    *,
    cookies: Sequence[Mapping[str, Any]] = (),
    headless: bool = True,
    render_wait_ms: int = RENDER_WAIT_MS,
) -> Path:
    """Screenshot ``url`` into ``output`` (full page) with Playwright's Chromium.

    ``cookies`` are added to the browser context before navigation (the Argo
    CD session token rides this way). Parent directories are created.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(_INSTALL_HINT) from exc

    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        try:
            context = browser.new_context(
                viewport={"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT}
            )
            if cookies:
                # Playwright types the list as its SetCookieParam TypedDict; the
                # callers pass plain name/value/url mappings of that shape.
                context.add_cookies(cast(Any, [dict(cookie) for cookie in cookies]))
            page = context.new_page()
            page.goto(url, wait_until="load")
            page.wait_for_timeout(render_wait_ms)
            page.screenshot(path=str(output), full_page=True)
        finally:
            browser.close()
    return output


def tunnel_options(func: Any) -> Any:
    """The --region / --via-ssm / --bastion-ttl-minutes / --yes options UI commands share."""
    func = click.option(
        "--yes",
        "-y",
        "assume_yes",
        is_flag=True,
        help="Skip the confirmation prompt when provisioning an `--via-ssm auto` bastion.",
    )(func)
    func = click.option(
        "--bastion-ttl-minutes",
        type=int,
        default=DEFAULT_BASTION_TTL_MINUTES,
        show_default=True,
        help="Self-terminate backstop (minutes) for an `--via-ssm auto` bastion.",
    )(func)
    func = click.option(
        "--via-ssm",
        "via_ssm",
        metavar="INSTANCE_ID|auto",
        help=(
            "Tunnel to the private API endpoint through an SSM-managed instance "
            "(requires the Session Manager plugin). "
            "Pass an instance id to use an existing one, or 'auto' to provision a "
            "self-terminating ephemeral bastion and tear it down afterwards. Used "
            "whenever private endpoint access is on, PUBLIC_AND_PRIVATE included."
        ),
    )(func)
    func = click.option("--region", "-r", help=_REGION_HELP)(func)
    return func


def _relay_port_forward_output(
    stream: Iterable[bytes], local_port: int, ready: threading.Event
) -> None:
    """Echo kubectl's stdout lines, setting ``ready`` at its listener on ``local_port``."""
    for raw in stream:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        click.echo(line)
        match = _FORWARDING_LINE.match(line)
        if match is not None and int(match.group("port")) == local_port:
            ready.set()


def exec_port_forward(
    cmd: Sequence[str],
    local_port: int,
    *,
    on_ready: Callable[[], object] | None = None,
    ready_timeout: float = FOREGROUND_PORT_FORWARD_READY_TIMEOUT_SECONDS,
) -> None:
    """Run the (validated) kubectl port-forward argv in the foreground until it exits.

    kubectl's output is relayed line by line, and ``on_ready`` runs once kubectl
    reports a listener on ``local_port`` (``Forwarding from 127.0.0.1:PORT ->
    ...``). kubectl prints that only after the API server accepted the forward,
    so a caller's "forwarding" message never precedes a working forward.

    Raises ``RuntimeError`` when kubectl exits, or ``ready_timeout`` passes,
    before that line, and when kubectl exits non-zero after it. kubectl's own
    error reaches the terminal on its inherited stderr. The process is stopped
    on the way out, Ctrl-C included.
    """
    process = subprocess.Popen(  # nosemgrep: dangerous-subprocess-use-audit - argv built by build_port_forward_command; list form, no shell=True
        list(cmd), stdout=subprocess.PIPE
    )
    ready = threading.Event()
    relay = threading.Thread(
        target=_relay_port_forward_output,
        args=(cast(IO[bytes], process.stdout), local_port, ready),
        name="kubectl-port-forward-output",
        daemon=True,
    )
    relay.start()
    try:
        deadline = time.monotonic() + ready_timeout
        while not ready.wait(_READY_POLL_SECONDS):
            if process.poll() is not None:
                # The listener line may still be in flight from the relay.
                relay.join(_RELAY_DRAIN_SECONDS)
                if ready.is_set():
                    break
                raise RuntimeError(
                    f"kubectl port-forward exited with code {process.returncode} before "
                    f"localhost:{local_port} was listening; its error is above."
                )
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"kubectl port-forward did not open localhost:{local_port} within "
                    f"{ready_timeout:g}s."
                )
        if on_ready is not None:
            on_ready()
        returncode = process.wait()
        if returncode != 0:
            raise RuntimeError(f"kubectl port-forward exited with code {returncode}.")
    finally:
        _stop_process(process)
        relay.join(_RELAY_DRAIN_SECONDS)
