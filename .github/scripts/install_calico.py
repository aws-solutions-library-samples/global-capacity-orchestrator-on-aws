#!/usr/bin/env python3
"""Install the pinned Calico release into the current kind cluster and wait for it.

Every ``integration:kind:*`` job that enforces NetworkPolicy runs this one
script (cluster-e2e, cost-pipeline, examples-smoke): kind's default kindnet
does not enforce NetworkPolicy, and Calico does, so the shipped policies are
really exercised.

Inputs (environment):

* ``CALICO_VERSION``, ``CALICO_SHA256``: the workflow-level pins in
  ``integration-tests.yml`` (required).
* ``RUNNER_TEMP``: where the manifest is downloaded (default: ``TMPDIR``, then
  ``/tmp``).
* ``CALICO_ROLLOUT_ATTEMPTS``: rollout waits before giving up (default 3).
* ``CALICO_RETRY_DELAY_SECONDS``: the pause between waits (default 15).

The manifest is downloaded to a file and checked against ``CALICO_SHA256``
before anything is applied. ``rollout status`` is used rather than ``kubectl
wait --for=condition=Ready pods -l ...``, which answers "no matching resources
found" when the pods are not scheduled yet, a race that fires within a second
of the apply; rollout status waits for the workload to exist, then for it to
become ready.

The wait is retried because calico-node readiness is a known CI flake: the
DaemonSet pulls its image from quay.io and runs the install-cni and
mount-bpffs init containers, which can exceed one timeout window under runner
image-pull latency or resource contention. The apply is idempotent, so each
attempt re-applies (a no-op once the objects exist) and waits again. After the
last failed attempt the script prints the kube-system pods, the calico-node
DaemonSet and pods, and recent events, so a genuine break is debuggable from
the log rather than just "timed out".

Budget: 3 attempts x (4m node + 2m controllers) plus two 15 s pauses, about
18.5 minutes at worst, inside every calling job's timeout-minutes.
"""

from __future__ import annotations

import hashlib
import os
import subprocess  # nosec B404 - fixed argv, never a shell string
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

MANIFEST_URL = (
    "https://raw.githubusercontent.com/projectcalico/calico/{version}/manifests/calico.yaml"
)

#: The download is retried by curl itself, as the other CI downloads are.
CURL_ARGUMENTS = (
    "--fail",
    "--show-error",
    "--location",
    "--connect-timeout",
    "15",
    "--max-time",
    "60",
    "--retry",
    "3",
    "--retry-all-errors",
    "--retry-max-time",
    "180",
    "--remove-on-error",
)

ROLLOUTS = (
    ("daemonset/calico-node", "4m"),
    ("deployment/calico-kube-controllers", "2m"),
)

DIAGNOSTICS = (
    ("kube-system pods", (("kubectl", "-n", "kube-system", "get", "pods", "-o", "wide"),)),
    (
        "describe calico-node",
        (
            ("kubectl", "-n", "kube-system", "describe", "daemonset/calico-node"),
            ("kubectl", "-n", "kube-system", "describe", "pods", "-l", "k8s-app=calico-node"),
        ),
    ),
)


def _run(command: Sequence[str]) -> int:
    print(f"+ {' '.join(command)}", flush=True)
    return subprocess.run(list(command), check=False).returncode  # nosec B603


def _required(environment: Mapping[str, str], name: str, meaning: str) -> str:
    value = environment.get(name, "")
    if not value:
        raise SystemExit(f"{name} must {meaning}")
    return value


def download_manifest(version: str, checksum: str, destination: Path) -> None:
    """Download Calico's manifest for ``version`` and check its SHA-256.

    Raises:
        SystemExit: the download failed or the file does not match ``checksum``.
    """
    url = MANIFEST_URL.format(version=version)
    if _run(["curl", *CURL_ARGUMENTS, "--output", str(destination), url]) != 0:
        raise SystemExit(f"could not download {url}")
    actual = hashlib.sha256(destination.read_bytes()).hexdigest()
    if actual != checksum:
        raise SystemExit(f"{destination}: SHA-256 {actual} does not match the pinned {checksum}")
    print(f"{destination}: OK")


def rollout_ready() -> bool:
    """Whether every Calico workload finished its rollout within its timeout."""
    return all(
        _run(["kubectl", "-n", "kube-system", "rollout", "status", name, f"--timeout={timeout}"])
        == 0
        for name, timeout in ROLLOUTS
    )


def print_diagnostics() -> None:
    for title, commands in DIAGNOSTICS:
        print(f"===== Diagnostics: {title} =====", flush=True)
        for command in commands:
            _run(command)
    print("===== Diagnostics: recent kube-system events =====", flush=True)
    events = subprocess.run(  # nosec B603 B607 - fixed argv
        ["kubectl", "-n", "kube-system", "get", "events", "--sort-by=.lastTimestamp"],
        capture_output=True,
        text=True,
        check=False,
    )
    print("\n".join(events.stdout.splitlines()[-50:]), flush=True)


def main(environment: Mapping[str, str] | None = None) -> int:
    env = os.environ if environment is None else environment
    version = _required(env, "CALICO_VERSION", "name the pinned Calico release")
    checksum = _required(env, "CALICO_SHA256", "be the pinned manifest checksum")
    attempts = int(env.get("CALICO_ROLLOUT_ATTEMPTS") or 3)
    delay = float(env.get("CALICO_RETRY_DELAY_SECONDS") or 15)
    directory = env.get("RUNNER_TEMP") or env.get("TMPDIR") or "/tmp"  # nosec B108 - CI scratch
    manifest = Path(directory) / "calico.yaml"
    download_manifest(version, checksum, manifest)
    if _run(["kubectl", "apply", "-f", str(manifest)]) != 0:
        return 1
    for attempt in range(1, attempts + 1):
        print(f"::group::Calico rollout attempt {attempt}/{attempts}", flush=True)
        # Re-applying is idempotent; it nudges anything that failed to schedule.
        _run(["kubectl", "apply", "-f", str(manifest)])
        if rollout_ready():
            print("Calico is ready.")
            print("::endgroup::", flush=True)
            return 0
        print(f"Calico not ready on attempt {attempt}/{attempts}.")
        print("::endgroup::", flush=True)
        if attempt < attempts:
            print(f"Retrying in {delay:g}s...", flush=True)
            time.sleep(delay)
    print(f"::error::Calico did not become ready after {attempts} attempts.", flush=True)
    print_diagnostics()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
