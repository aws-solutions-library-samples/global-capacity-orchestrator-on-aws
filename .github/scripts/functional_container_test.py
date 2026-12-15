#!/usr/bin/env python3
"""Boot a distroless service image under the pod's runtime constraints and assert its serving contract.

What it asserts, in order:

1. The container boots to a serving state under the constraints the pod
   securityContext enforces: read-only root filesystem, tmpfs ``/tmp``,
   uid:gid 1000:1000, all capabilities dropped, no-new-privileges.
2. Each ``--probe "path=code[=body-substring]"`` returns the expected HTTP
   status (and body substring when given): liveness and readiness endpoints,
   auth fail-closed 503s, degraded-dependency 503s.
3. Each ``--exec-python`` payload runs inside the live container through
   ``docker exec``, the mechanism kubelet uses for exec probes and preStop
   hooks. The images ship no shell, so python is the only executable; this
   proves the manifests' ``["python", "-c", ...]`` command shapes work against
   the running distroless container.
4. With ``--min-uptime N``, the service still serves N seconds after boot
   (guards "boots, then crash-loops on unreachable dependencies").
5. ``docker stop`` (SIGTERM, then SIGKILL after ``--stop-timeout``) exits with
   ``--expect-stop-exit`` (default 0). Every service job expects 0: the uvicorn
   services shut down gracefully, and inference-monitor's SIGTERM handler ends
   its pass at an endpoint boundary and releases its Lease.

Kubernetes-dependent behavior (RBAC, reconciliation, NetworkPolicy) is out of
scope; ``integration:kind:cluster-e2e`` owns it. This script owns the
container-level contract that kind deliberately does not probe. The container
is removed when the script ends, however it ends.

Usage::

    functional_container_test.py --image svc:ci --name svc-fn --host-port 18080 \\
      [--container-port 8080] [--wait-path /healthz] [--env K=V]... \\
      [--kubeconfig FILE] [--probe "path=code[=substring]"]... \\
      [--exec-python "code"]... [--min-uptime N] \\
      [--expect-stop-exit 0] [--stop-timeout 30] [--boot-timeout 60]
"""

from __future__ import annotations

import argparse
import subprocess  # nosec B404 - fixed argv, never a shell string
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass

#: The pod securityContext of lambda/kubectl-applier-simple/manifests/3*.yaml:
#: readOnlyRootFilesystem, runAsUser/runAsGroup 1000, capabilities drop ALL,
#: allowPrivilegeEscalation false, and the /tmp emptyDir the manifests mount.
POD_CONSTRAINTS = (
    "--read-only",
    "--tmpfs",
    "/tmp:rw,size=64m,mode=1777",  # nosec B108  # the container's tmpfs mount point, not a host path
    "--user",
    "1000:1000",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
)

#: Seconds between polls while the service boots.
POLL_SECONDS = 2.0


class TestFailed(Exception):
    """The container broke its contract; the message says how."""


@dataclass(frozen=True)
class Probe:
    path: str
    status: int
    body: str  # empty: any body

    @classmethod
    def parse(cls, spec: str) -> Probe:
        """``path=code[=body-substring]``; the body may itself contain ``=``."""
        parts = spec.split("=", 2)
        if len(parts) < 2 or not parts[1].isdigit():
            raise argparse.ArgumentTypeError(f"--probe must be path=code[=body]: {spec!r}")
        return cls(parts[0], int(parts[1]), parts[2] if len(parts) == 3 else "")


def http_get(url: str) -> tuple[int, str]:
    """The status and body of GET ``url``; status 0 when nothing answered."""
    try:
        # nosemgrep: dynamic-urllib-use-detected - http://127.0.0.1:<port> built by this script
        with urllib.request.urlopen(url, timeout=10) as response:  # nosec B310  # a loopback URL
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except urllib.error.URLError, OSError:
        return 0, ""


def docker(*arguments: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosec B603 B607 - fixed argv
        ["docker", *arguments], capture_output=capture, text=True, check=False
    )


def _running(name: str) -> bool:
    inspected = docker("inspect", "-f", "{{.State.Running}}", name, capture=True)
    return inspected.stdout.strip() == "true"


def parse_arguments(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--image", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--host-port", required=True)
    parser.add_argument("--container-port", default="8080")
    parser.add_argument("--wait-path", default="/healthz")
    parser.add_argument("--env", action="append", default=[])
    parser.add_argument("--kubeconfig", default="")
    parser.add_argument("--probe", action="append", default=[], type=Probe.parse)
    parser.add_argument("--exec-python", action="append", default=[])
    parser.add_argument("--min-uptime", type=int, default=0)
    parser.add_argument("--expect-stop-exit", type=int, default=0)
    parser.add_argument("--stop-timeout", type=int, default=30)
    parser.add_argument("--boot-timeout", type=int, default=60)
    return parser.parse_args(argv)


def run_command(arguments: argparse.Namespace) -> list[str]:
    command = [
        "run",
        "-d",
        "--name",
        arguments.name,
        *POD_CONSTRAINTS,
        "-p",
        f"127.0.0.1:{arguments.host_port}:{arguments.container_port}",
    ]
    for pair in arguments.env:
        command += ["-e", pair]
    if arguments.kubeconfig:
        # A static kubeconfig pointing at an unreachable API server: the
        # kubernetes client parses it at start without connecting, which is
        # what lets these services reach their serving state outside a cluster.
        command += ["-v", f"{arguments.kubeconfig}:/kubeconfig:ro", "-e", "KUBECONFIG=/kubeconfig"]
    return [*command, arguments.image]


def wait_until_serving(arguments: argparse.Namespace, base_url: str) -> None:
    deadline = time.monotonic() + arguments.boot_timeout
    while True:
        status, _body = http_get(f"{base_url}{arguments.wait_path}")
        if status == 200:
            print(f"{arguments.name}: serving ({arguments.wait_path} -> 200)", flush=True)
            return
        if not _running(arguments.name):
            raise TestFailed(
                f"container exited during startup (last {arguments.wait_path} code: {status})"
            )
        if time.monotonic() >= deadline:
            raise TestFailed(
                f"{arguments.wait_path} never returned 200 within {arguments.boot_timeout}s "
                f"(last: {status})"
            )
        time.sleep(POLL_SECONDS)


def check_probes(arguments: argparse.Namespace, base_url: str) -> None:
    for probe in arguments.probe:
        status, body = http_get(f"{base_url}{probe.path}")
        if status != probe.status:
            print(f"response body: {body}", flush=True)
            raise TestFailed(f"GET {probe.path}: expected HTTP {probe.status}, got {status}")
        if probe.body and probe.body not in body:
            print(f"response body: {body}", flush=True)
            raise TestFailed(f"GET {probe.path}: body does not contain '{probe.body}'")
        matched = f' (body matches "{probe.body}")' if probe.body else ""
        print(f"{arguments.name}: GET {probe.path} -> {status}{matched} OK", flush=True)


def check_exec_commands(arguments: argparse.Namespace) -> None:
    for snippet in arguments.exec_python:
        if docker("exec", arguments.name, "python", "-c", snippet).returncode != 0:
            raise TestFailed(f"exec command failed in live container: python -c '{snippet}'")
        print(f"{arguments.name}: exec python -c '{snippet}' OK", flush=True)


def check_uptime(arguments: argparse.Namespace, base_url: str) -> None:
    if arguments.min_uptime <= 0:
        return
    time.sleep(arguments.min_uptime)
    if not _running(arguments.name):
        raise TestFailed(f"container died within {arguments.min_uptime}s of becoming healthy")
    status, _body = http_get(f"{base_url}{arguments.wait_path}")
    if status != 200:
        raise TestFailed(
            f"{arguments.wait_path} degraded to {status} after {arguments.min_uptime}s"
        )
    print(
        f"{arguments.name}: still serving after {arguments.min_uptime}s with unreachable "
        "dependencies OK",
        flush=True,
    )


def check_shutdown(arguments: argparse.Namespace) -> None:
    docker("stop", "-t", str(arguments.stop_timeout), arguments.name, capture=True)
    inspected = docker("inspect", "-f", "{{.State.ExitCode}}", arguments.name, capture=True)
    exit_code = inspected.stdout.strip()
    if exit_code != str(arguments.expect_stop_exit):
        raise TestFailed(
            f"SIGTERM shutdown: expected exit {arguments.expect_stop_exit}, got {exit_code}"
        )
    print(f"{arguments.name}: SIGTERM shutdown exited {exit_code} OK", flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(list(sys.argv[1:] if argv is None else argv))
    base_url = f"http://127.0.0.1:{arguments.host_port}"
    try:
        if docker(*run_command(arguments)).returncode != 0:
            raise TestFailed(f"docker run {arguments.image} failed")
        wait_until_serving(arguments, base_url)
        check_probes(arguments, base_url)
        check_exec_commands(arguments)
        check_uptime(arguments, base_url)
        check_shutdown(arguments)
    except TestFailed as failure:
        print(f"::error::{arguments.name}: {failure}", flush=True)
        print(f"===== {arguments.name}: container logs =====", flush=True)
        docker("logs", arguments.name)
        return 1
    finally:
        docker("rm", "-f", arguments.name, capture=True)
    print(f"{arguments.name}: functional container test PASSED", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
