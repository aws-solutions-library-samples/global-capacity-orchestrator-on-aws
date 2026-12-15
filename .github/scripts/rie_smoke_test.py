#!/usr/bin/env python3
"""Invoke a Lambda container image through its Runtime Interface Emulator and check the reply.

What it asserts, in order:

1. The image boots the Lambda runtime under the platform's filesystem
   contract: a read-only root with a writable ``/tmp`` only (which also proves
   the precompiled, ``PYTHONDONTWRITEBYTECODE`` images never write bytecode at
   cold start).
2. The emulator accepts an Invoke within ``--boot-timeout`` seconds: the CMD
   handler string resolves, and the handler module's whole import graph loads
   inside the image, not merely on the CI runner.
3. POSTing ``--event`` returns the exact error envelope the handler raises for
   that synthetic event (``--expect-error-type`` and
   ``--expect-message-substring``), so request decoding and dispatch run
   offline, with no AWS credentials and no network beyond localhost.

The probe events make the handler raise before its first AWS SDK call; a
handler that suddenly reaches the network fails with a different error type,
which is the point. The AWS Lambda base images bundle the emulator, and their
entrypoint runs it whenever ``AWS_LAMBDA_RUNTIME_API`` is unset, so a plain
``docker run`` serves the runtime API on port 8080. The container is removed
when the script ends, however it ends.

Usage::

    rie_smoke_test.py --image lambda-img:ci --name lambda-rie --host-port 19000 \\
      --event '{"RequestType": "CiSmoke"}' \\
      --expect-error-type ValueError \\
      --expect-message-substring "Unsupported certificate manager event" \\
      [--env K=V]... [--boot-timeout 90]
"""

from __future__ import annotations

import argparse
import json
import subprocess  # nosec B404 - fixed argv, never a shell string
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Sequence

#: Seconds between attempts at the first invocation.
POLL_SECONDS = 2.0


class SmokeFailed(Exception):
    """The image broke its contract; the message says how."""


def docker(*arguments: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosec B603 B607 - fixed argv
        ["docker", *arguments], capture_output=capture, text=True, check=False
    )


def invoke(url: str, event: str) -> str:
    """The body the emulator answers ``event`` with; empty when nothing answered."""
    request = urllib.request.Request(url, data=event.encode("utf-8"), method="POST")
    try:
        # nosemgrep: dynamic-urllib-use-detected - http://127.0.0.1:<port> built by this script
        with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310  # loopback
            return str(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as error:
        return str(error.read().decode("utf-8", "replace"))
    except urllib.error.URLError, OSError:
        return ""


def parse_arguments(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--image", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--host-port", required=True)
    parser.add_argument("--event", required=True)
    parser.add_argument("--expect-error-type", required=True)
    parser.add_argument("--expect-message-substring", required=True)
    parser.add_argument("--boot-timeout", type=int, default=90)
    parser.add_argument("--env", action="append", default=[])
    return parser.parse_args(argv)


def check_envelope(response: str, error_type: str, substring: str) -> str:
    """The handler's verdict line when ``response`` is the designed error envelope.

    Raises:
        SmokeFailed: the reply is not JSON, not an envelope, or another error.
    """
    try:
        envelope = json.loads(response)
    except ValueError:
        raise SmokeFailed(f"RIE reply is not JSON: {response[:400]}") from None
    if not isinstance(envelope, dict):
        raise SmokeFailed(f"RIE reply is not an error envelope: {response[:400]}")
    actual_type = str(envelope.get("errorType", ""))
    message = str(envelope.get("errorMessage", ""))
    if actual_type != error_type:
        raise SmokeFailed(
            f"expected errorType {error_type!r}, got {actual_type!r} (message: {message[:200]!r})"
        )
    if substring not in message:
        raise SmokeFailed(f"expected errorMessage to contain {substring!r}, got {message[:400]!r}")
    return f"handler raised {actual_type} as designed: {message[:120]}"


def first_reply(arguments: argparse.Namespace) -> str:
    url = f"http://127.0.0.1:{arguments.host_port}/2015-03-31/functions/function/invocations"
    deadline = time.monotonic() + arguments.boot_timeout
    while True:
        response = invoke(url, arguments.event)
        if response:
            return response
        if time.monotonic() >= deadline:
            raise SmokeFailed(
                f"RIE endpoint for {arguments.image} did not answer within "
                f"{arguments.boot_timeout}s"
            )
        listed = docker("ps", "-q", "--filter", f"name=^{arguments.name}$", capture=True)
        if not listed.stdout.strip():
            raise SmokeFailed(f"container {arguments.name} exited before serving an invocation")
        time.sleep(POLL_SECONDS)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(list(sys.argv[1:] if argv is None else argv))
    docker("rm", "-f", arguments.name, capture=True)
    environment = [flag for pair in arguments.env for flag in ("--env", pair)]
    try:
        started = docker(
            "run",
            "-d",
            "--name",
            arguments.name,
            # The deployed filesystem contract: read-only, with a writable /tmp.
            "--read-only",
            "--tmpfs",
            "/tmp",  # nosec B108  # the container's tmpfs mount point, not a host path
            "-p",
            f"{arguments.host_port}:8080",
            *environment,
            arguments.image,
            capture=True,
        )
        if started.returncode != 0:
            raise SmokeFailed(f"docker run {arguments.image} failed: {started.stderr.strip()}")
        response = first_reply(arguments)
        print(f"RIE response: {response}", flush=True)
        print(
            check_envelope(
                response, arguments.expect_error_type, arguments.expect_message_substring
            ),
            flush=True,
        )
    except SmokeFailed as failure:
        print(f"::error::{failure}", file=sys.stderr, flush=True)
        docker("logs", arguments.name)
        return 1
    finally:
        docker("rm", "-f", arguments.name, capture=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
