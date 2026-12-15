"""Shared helpers for the GCO demo scripts.

``live_demo.py`` and the recorders (``record_demo.py``, ``record_deploy.py``,
``record_destroy.py`` and ``record_autopilot.py``) import this module, and so
do the tests, which therefore exercise the code the demos run. It holds:

* terminal output: colours from ``tput``, banners, section headers, narration
  lines, and ``run_cmd``, which shows a command and its indented output;
* the waits a live demo needs (a Kubernetes Job, an inference endpoint's first
  real completion) and the reports that refuse to claim what did not happen;
* feature detection from ``cdk.json`` and ``GCO_DEMO_ENABLE``;
* the guards a recording passes before it may change anything: the exact Git
  commit, the AWS account and the kubectl context, plus a lock that serializes
  the recorders across linked worktrees;
* the cast passes that run before a recording is published. ``sanitize_cast``
  and ``verify_cast_sanitized`` keep AWS account IDs, access-key IDs and the
  recording user's home directory out of the recordings this public repository
  publishes; ``strip_emoji_from_cast`` rewrites the glyphs agg cannot render;
* ``render_gif`` and the paired cast/GIF publication with rollback, and the
  preflight, signal and cleanup machinery the recorders share.

The module is imported, never run. Every external tool it calls (``tput``,
``gco``, ``kubectl``, ``aws``, ``git``, ``agg``, ``du``) is looked up on PATH
when it is called, which is how the tests fake them.
"""

from __future__ import annotations

import json
import os
import random
import re
import shlex
import shutil
import signal
import subprocess  # nosec B404  # argv lists, plus the demo's own fixed command strings
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, fields
from pathlib import Path
from types import FrameType
from typing import Any

# ── Output ───────────────────────────────────────────────────────────────────
# Every line is flushed as it is written: the demos interleave their own output
# with the output of the commands they run, and those commands write straight
# to the inherited stdout.


def out(text: str = "") -> None:
    """Print one line to stdout."""
    print(text, flush=True)


def write(text: str) -> None:
    """Print ``text`` to stdout without a newline (for ``\\r`` progress lines)."""
    sys.stdout.write(text)
    sys.stdout.flush()


def err(text: str) -> None:
    """Print one line to stderr."""
    print(text, file=sys.stderr, flush=True)


def write_bytes(data: bytes) -> None:
    """Copy a command's raw output to stdout, after any pending text."""
    sys.stdout.flush()
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


class DemoExit(Exception):
    """Ends a demo or recorder with ``code`` once its cleanup has run."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


# ── Running commands ─────────────────────────────────────────────────────────


def exit_status(returncode: int) -> int:
    """A process status as a shell reports it: a signal N becomes 128 + N."""
    return 128 - returncode if returncode < 0 else returncode


def run(
    argv: Sequence[str],
    *,
    stdout: int | None = None,
    stderr: int | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Run ``argv`` and return its status; 127 when the program is not installed."""
    sys.stdout.flush()
    try:
        completed = subprocess.run(  # nosec B603  # argv list, no shell
            list(argv), stdout=stdout, stderr=stderr, cwd=cwd, env=env, check=False
        )
    except FileNotFoundError:
        return 127
    except PermissionError:
        return 126
    return exit_status(completed.returncode)


def capture(
    argv: Sequence[str],
    *,
    stderr: int | None = subprocess.DEVNULL,
    cwd: str | Path | None = None,
    strip: bool = True,
) -> tuple[int, str]:
    """Run ``argv`` and return its status and its stdout without trailing newlines.

    The output is what a shell's ``$(...)`` would hold (``strip=False`` keeps
    the trailing newlines). ``stderr`` defaults to discarded; pass
    ``subprocess.STDOUT`` to capture it too (``2>&1``) or ``None`` to let it
    reach the terminal.
    """
    sys.stdout.flush()
    try:
        completed = subprocess.run(  # nosec B603  # argv list, no shell
            list(argv),
            stdout=subprocess.PIPE,
            stderr=stderr,
            cwd=cwd,
            check=False,
        )
    except FileNotFoundError:
        return 127, ""
    except PermissionError:
        return 126, ""
    text = completed.stdout.decode("utf-8", errors="replace")
    return exit_status(completed.returncode), text.rstrip("\n") if strip else text


def quiet(argv: Sequence[str]) -> int:
    """Run ``argv`` with its output discarded (``>/dev/null 2>&1``); its status."""
    return run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def output_lines(text: str) -> list[str]:
    """The lines ``grep`` sees in ``text``: a final newline ends a line, it does not start one."""
    if not text:
        return []
    return text.removesuffix("\n").split("\n")


def first_line(text: str) -> str:
    """What ``| head -1`` keeps of ``text``."""
    return text.split("\n", 1)[0]


def run_required(argv: Sequence[str]) -> None:
    """Run ``argv``; a failure ends the script with its status, as ``set -e`` did."""
    status = run(argv)
    if status == 127:
        err(f"{argv[0]}: command not found")
    if status != 0:
        raise DemoExit(status)


def sleep(seconds: float) -> None:
    """Pause the demo (one seam for the tests to replace)."""
    time.sleep(seconds)


def read_line() -> tuple[str, bool]:
    """Read a line as ``read -r VAR`` does: trimmed, and whether it ended in a newline.

    A shell's ``read`` fails at end of input even when it read a partial line;
    the scripts ran under ``set -e``, so that failure ended them.
    """
    line = sys.stdin.readline()
    return line.rstrip("\n").strip(" \t"), line.endswith("\n")


# ── Colours ──────────────────────────────────────────────────────────────────
# tput keeps the escape codes right for the terminal in use; with no terminal,
# no tput or TERM=dumb every colour is the empty string.


@dataclass
class Style:
    """The terminal attributes the demos use; all empty without a colour terminal."""

    bold: str = ""
    dim: str = ""
    reset: str = ""
    cyan: str = ""
    green: str = ""
    yellow: str = ""
    magenta: str = ""
    blue: str = ""
    white: str = ""
    red: str = ""
    bg_blue: str = ""


#: The ``tput`` arguments of each attribute, in the order they are looked up.
TPUT_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "bold": ("bold",),
    "dim": ("dim",),
    "reset": ("sgr0",),
    "cyan": ("setaf", "6"),
    "green": ("setaf", "2"),
    "yellow": ("setaf", "3"),
    "magenta": ("setaf", "5"),
    "blue": ("setaf", "4"),
    "white": ("setaf", "7"),
    "red": ("setaf", "1"),
    "bg_blue": ("setab", "4"),
}

STYLE = Style()


def terminal_type() -> str:
    """``$TERM``, with ``dumb`` standing in for an unset or empty value."""
    return os.environ.get("TERM") or "dumb"


def setup_colors() -> None:
    """Fill ``STYLE`` from ``tput`` when stdout is a colour-capable terminal."""
    enabled = os.isatty(1) and shutil.which("tput") is not None and terminal_type() != "dumb"
    for field in fields(Style):
        value = ""
        if enabled:
            _, value = capture(["tput", *TPUT_CAPABILITIES[field.name]], stderr=None)
        setattr(STYLE, field.name, value)


# ── Pauses ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Pauses:
    """Narration pauses in seconds; GCO_DEMO_FAST (any value) shortens them."""

    short: int
    long: int


def setup_pauses() -> Pauses:
    """The pauses for this run: 1/2 seconds with GCO_DEMO_FAST set, 3/5 without."""
    if os.environ.get("GCO_DEMO_FAST"):
        return Pauses(short=1, long=2)
    return Pauses(short=3, long=5)


# ── Display helpers ──────────────────────────────────────────────────────────

#: The rule under and over a command's output in ``run_cmd``.
COMMAND_RULE = "─" * 60
#: The rule around a preflight's results line.
RESULTS_RULE = "─" * 62


def tput_columns(default: int) -> int:
    """``tput cols``, or ``default`` when tput is missing, fails or prints no number.

    tput runs with its stdout captured, so it reports the terminal's width only
    through an exported ``COLUMNS``; the recorders export it for that reason.
    """
    status, text = capture(["tput", "cols"])
    if status == 0 and text.strip().isdecimal():
        return int(text)
    return default


def _frame_width() -> int:
    """The banner and divider width: the terminal's, capped at 120 columns."""
    return min(tput_columns(72), 120)


def _toward_zero(numerator: int, denominator: int) -> int:
    """Integer division rounding toward zero, as shell arithmetic does."""
    quotient = abs(numerator) // denominator
    return quotient if numerator >= 0 else -quotient


def _spaces(width: int) -> str:
    """``printf '%*s' width ''``: a negative width pads to its absolute value."""
    return " " * abs(width)


def banner(text: str) -> None:
    """A full-width title bar three lines tall, with ``text`` centred in it."""
    width = _frame_width()
    pad_left = _toward_zero(width - len(text), 2)
    pad_right = width - len(text) - pad_left
    bar = f"{STYLE.bg_blue}{STYLE.white}{STYLE.bold}"
    out()
    out(f"{bar}{_spaces(width)}{STYLE.reset}")
    out(f"{bar}{_spaces(pad_left)}{text}{_spaces(pad_right)}{STYLE.reset}")
    out(f"{bar}{_spaces(width)}{STYLE.reset}")
    out()


def section_header(number: int | str, title: str, color: str | None = None) -> None:
    """A numbered section title between two full-width rules (cyan by default)."""
    color = color or STYLE.cyan
    divider = "━" * _frame_width()
    out()
    out(f"{color}{STYLE.bold}{divider}{STYLE.reset}")
    out(f"{color}{STYLE.bold}  [{number}]  {title}{STYLE.reset}")
    out(f"{color}{STYLE.bold}{divider}{STYLE.reset}")
    out()


def narrate(text: str) -> None:
    out(f"  {STYLE.dim}{text}{STYLE.reset}")


def highlight(text: str) -> None:
    out(f"  {STYLE.yellow}{STYLE.bold}▸ {text}{STYLE.reset}")


def success(text: str) -> None:
    out(f"  {STYLE.green}{STYLE.bold}✓ {text}{STYLE.reset}")


def warn(text: str) -> None:
    out(f"  {STYLE.red}{STYLE.bold}⚠ {text}{STYLE.reset}")


def spacer() -> None:
    out()


def feature_status(enabled: bool) -> str:
    """``enabled`` in green or ``disabled`` dimmed."""
    if enabled:
        return f"{STYLE.green}enabled{STYLE.reset}"
    return f"{STYLE.dim}disabled{STYLE.reset}"


def run_prefixed(command: str, prefix: bytes = b"  ") -> int:
    """Run a shell command with stderr merged into stdout, each line indented.

    Returns the command's status. The output is copied as it arrives, byte for
    byte, so a final line without a newline stays without one.
    """
    sys.stdout.flush()
    # A shell runs the command because the demos' commands are their own fixed
    # strings, printed before they run, and some use pipes and redirections.
    process = subprocess.Popen(  # nosec B602  # the demos' own fixed command strings
        command,
        shell=True,  # nosemgrep: python.lang.security.audit.subprocess-shell-true.subprocess-shell-true
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert process.stdout is not None  # nosec B101  # stdout=PIPE above
    with process.stdout:
        for line in process.stdout:
            write_bytes(prefix + line)
    return exit_status(process.wait())


def run_cmd(command: str, *, exit_on_failure: bool = False) -> int:
    """Show ``command`` as a prompt, run it, indent its output; return its status.

    With ``exit_on_failure`` a failing command ends the script with its status
    straight after its output, before the closing rule: what the shell scripts
    did under ``set -e`` for a command that was not allowed to fail.
    """
    out()
    out(f"  {STYLE.magenta}$ {STYLE.white}{STYLE.bold}{command}{STYLE.reset}")
    out(f"  {STYLE.dim}{COMMAND_RULE}{STYLE.reset}")
    status = run_prefixed(command)
    if exit_on_failure and status != 0:
        raise DemoExit(status)
    out(f"  {STYLE.dim}{COMMAND_RULE}{STYLE.reset}")
    if status != 0:
        warn(f"Command exited with code {status}")
    return status


def wait_for_inference_generation(endpoint: str, attempts: int = 4, delay_seconds: int = 10) -> int:
    """Wait until ``endpoint`` answers one real completion through the global route.

    Kubernetes readiness proves only the pod-local health endpoint. Before the
    visible demo prompt, a one-token completion goes through the same unpinned
    global API route the live demo narrates. The retry is deliberate and lives
    here, at the workflow level: the generic client never replays a POST.
    Returns 0 once a completion succeeds, 1 after ``attempts`` failures.
    """
    for attempt in range(1, attempts + 1):
        invoke = ["gco", "inference", "invoke", endpoint]
        if quiet([*invoke, "-p", "Reply with ready.", "--max-tokens", "1"]) == 0:
            return 0
        if attempt < attempts:
            narrate(
                f"The global inference route is still converging; retrying in {delay_seconds}s..."
            )
            sleep(delay_seconds)
    return 1


def cleanup_inference_endpoint(endpoint: str) -> int:
    """Delete ``endpoint`` as a fallback; 1 with a warning when that fails.

    Used after an ambiguous deployment failure and on abnormal exits. The
    caller's own status is preserved, but a possible GPU leak is never hidden.
    """
    if quiet(["gco", "inference", "delete", endpoint, "-y"]) == 0:
        return 0
    err(f"WARNING: inference endpoint '{endpoint}' may still be running.")
    err(f"Run: gco inference delete {endpoint} -y")
    return 1


def report_inference_lifecycle_result(invoke_ok: int, delete_ok: int) -> int:
    """Claim the full inference lifecycle only when generation and cleanup both succeeded."""
    if invoke_ok != 1:
        warn("Inference generation failed; refusing to publish a false-success recording.")
        return 1
    if delete_ok != 1:
        warn("Inference cleanup failed; refusing to publish an incomplete lifecycle recording.")
        return 1
    success("Endpoint deployed, invoked, and torn down — full lifecycle.")
    return 0


def report_feature_result(submitted_ok: int, label: str, claim: str) -> int:
    """Print an optional section's success claim only when its workload was submitted.

    The same fail-closed rule as ``report_inference_lifecycle_result``, applied
    to the optional feature sections. Their commands are individually forgiving
    (a failed submit is tolerated, ``wait_for_job`` always returns 0, and the
    kubectl reads fall back to a placeholder line), so without this check a
    section would print a green claim about FSx throughput or Valkey caching
    even when nothing was ever submitted. In a published recording an unearned
    claim is worse than a missing section.

    A feature can be absent for two reasons that look the same here: it was
    named in GCO_DEMO_ENABLE but never deployed, or it is deployed and broken.
    Both make the claim false, so both fail. A guarded recording gets 1 back
    and publishes nothing; a live presentation gets a warning and goes on.
    """
    if submitted_ok == 1:
        success(claim)
        return 0
    warn(f"{label} did not run: its workload could not be submitted.")
    narrate(f"Verify {label} is actually deployed — a section enabled through")
    narrate("GCO_DEMO_ENABLE still needs the matching 'deploy-all --enable'.")
    if os.environ.get("GCO_DEMO_GUARDED_RECORDING") == "1":
        warn("Refusing to publish a recording that claims an unproven feature.")
        return 1
    return 0


def pause_for_audience() -> int:
    """Wait for Enter (one second with GCO_DEMO_NONINTERACTIVE=1); 1 at end of input."""
    if os.environ.get("GCO_DEMO_NONINTERACTIVE") == "1":
        sleep(1)
        return 0
    out()
    out(f"  {STYLE.dim}Press Enter to continue...{STYLE.reset}")
    _, complete = read_line()
    return 0 if complete else 1


def _pad_bytes(text: str, width: int) -> str:
    """Left-justify ``text`` in ``width`` bytes, the way the shell's printf ``%-Ns`` counts."""
    return text + " " * max(0, width - len(text.encode("utf-8")))


def countdown(message: str, seconds: int) -> None:
    """Count ``seconds`` down on one line, then end it with ``<message> done.``."""
    for remaining in range(seconds, 0, -1):
        write(f"\r  {STYLE.dim}{message} {remaining}...{STYLE.reset}")
        sleep(1)
    write(f"\r  {STYLE.dim}{_pad_bytes(message + ' done.', 60)}{STYLE.reset}\n")


def prefix_lines(data: bytes, prefix: bytes) -> bytes:
    """``sed 's/^/<prefix>/'``: indent every line, keeping a missing final newline missing."""
    if not data:
        return b""
    parts = data.split(b"\n")
    tail = parts.pop()
    body = b"".join(prefix + part + b"\n" for part in parts)
    return body + (prefix + tail if tail else b"")


def _seconds() -> int:
    """A whole-second clock, like the shell's ``$SECONDS``."""
    return int(time.monotonic())


def wait_for_job(job: str, namespace: str, budget: int = 240) -> int:
    """Wait for a Kubernetes Job to complete, with a live progress line; always 0.

    Used by the live demo, where the audience should see a job's final logs: a
    fixed sleep fell short whenever image pulls or node provisioning pushed
    completion past the window. ``budget`` is a deadline in seconds, not a
    target; a job that finishes sooner returns at once. GCO_DEMO_FAST does not
    shrink it, because that flag is for narration pauses, not real work.

    The result is always 0, even on a timeout or a failed job, so a slow job
    cannot end a recording mid-demo: the next ``kubectl logs`` or ``kubectl
    get`` shows the state. On a timeout the job's pods are listed first, so the
    narration that follows still makes sense.
    """
    start = _seconds()
    deadline = start + budget
    # The Job may not be in the API yet: `submit-direct` returns before the
    # apply has propagated across a cold control plane.
    while _seconds() < deadline:
        if quiet(["kubectl", "get", f"job/{job}", "-n", namespace]) == 0:
            break
        write(f"\r  {STYLE.dim}Waiting for job/{job} to register...{STYLE.reset}")
        sleep(1)
    # kubectl's own wait returns as soon as the condition holds.
    remaining = max(deadline - _seconds(), 5)
    write(
        f"\r  {STYLE.dim}Waiting for job/{job} to complete (up to {remaining}s)...{STYLE.reset}\n"
    )
    wait = ["kubectl", "wait", "--for=condition=complete", f"job/{job}", "-n", namespace]
    if quiet([*wait, f"--timeout={remaining}s"]) == 0:
        elapsed = _seconds() - start
        write(
            f"  {STYLE.green}{STYLE.bold}✓{STYLE.reset} {STYLE.dim}job/{job} completed in "
            f"{elapsed}s{STYLE.reset}\n"
        )
        return 0
    write(
        f"  {STYLE.yellow}{STYLE.bold}!{STYLE.reset} {STYLE.dim}job/{job} still running after "
        f"{budget}s — showing latest pod status{STYLE.reset}\n"
    )
    sys.stdout.flush()
    pods = subprocess.run(  # nosec B603 B607  # argv list, kubectl from PATH
        ["kubectl", "get", "pods", "-n", namespace, "-l", f"job-name={job}", "--no-headers"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    write_bytes(prefix_lines(pods.stdout, b"    "))
    return 0


# ── Feature detection ────────────────────────────────────────────────────────
# cdk.json is read with the semantics of the jq queries the shell scripts used:
# a missing key, null or false falls back to the default, and a value is shown
# the way `jq -r` prints it.


def load_cdk_json(cdk: str | Path) -> Any:
    """The parsed ``cdk.json``."""
    return json.loads(Path(cdk).read_text(encoding="utf-8"))


def lookup(document: Any, keys: Sequence[str | int]) -> Any:
    """The value at ``keys`` (object keys or list indexes), or None when absent."""
    value = document
    for key in keys:
        if isinstance(key, int) and isinstance(value, list) and -len(value) <= key < len(value):
            value = value[key]
        elif isinstance(key, str) and isinstance(value, dict):
            value = value.get(key)
        else:
            return None
    return value


def jq_text(value: Any, default: str) -> str:
    """``value // default`` as ``jq -r`` prints it."""
    if value is None or value is False:
        return default
    if value is True:
        return "true"
    if isinstance(value, str):
        return value
    if isinstance(value, int | float):
        return json.dumps(value)
    return json.dumps(value, indent=2)


def cdk_text(cdk: str | Path, keys: Sequence[str | int], default: str) -> str:
    """One ``cdk.json`` value as text, e.g. ``.context.project_name // "gco"``."""
    return jq_text(lookup(load_cdk_json(cdk), keys), default)


#: Each optional feature the live demo can show, and where cdk.json enables it.
#: The names are the GCO_DEMO_ENABLE (and ``deploy-all --enable``) names.
FEATURE_FLAGS: dict[str, tuple[str, ...]] = {
    "volcano": ("helm", "volcano"),
    "kueue": ("helm", "kueue"),
    "yunikorn": ("helm", "yunikorn"),
    "slurm": ("helm", "slurm"),
    "fsx_lustre": ("fsx_lustre",),
    "valkey": ("valkey",),
    "aurora_pgvector": ("aurora_pgvector",),
    "vector_store": ("vector_store",),
}


@dataclass(frozen=True)
class Features:
    """Which optional sections a live demo enters."""

    volcano: bool
    kueue: bool
    yunikorn: bool
    slurm: bool
    fsx_lustre: bool
    valkey: bool
    aurora_pgvector: bool
    vector_store: bool


#: The whitespace ``tr -d '[:space:]'`` removes.
_ASCII_WHITESPACE = frozenset(" \t\n\r\x0b\x0c")


def demo_feature_forced(wanted: str) -> bool:
    """True when GCO_DEMO_ENABLE names the feature or chart ``wanted``.

    The variable carries the same comma-separated names as ``gco stacks
    deploy-all --enable``, which is the whole point: the recorders derive both
    values from one knob, so a session can never deploy a feature and then skip
    demonstrating it (or narrate a feature it never deployed). Matching is on
    whole names, and whitespace anywhere is ignored.

    GCO ships every optional add-on disabled in cdk.json because each one has a
    recurring cost, so a full-topology demo needs a run-scoped override rather
    than a committed config change (docs/CUSTOMIZATION.md, "Run-scoped
    enablement overrides"). Names without a demo section (keda, cert_manager,
    ...) are accepted and have no effect here; they still reach the deploy. A
    typo is caught by the deploy itself, which validates ``--enable`` against
    gco/enablement_overrides.py before making any AWS call.
    """
    raw = os.environ.get("GCO_DEMO_ENABLE", "")
    requested = "".join(ch for ch in raw if ch not in _ASCII_WHITESPACE)
    return f",{wanted}," in f",{requested},"


#: Run by ``verify_enablement_overrides`` with the checkout as the working
#: directory, so the names are checked against that checkout's own code.
_OVERRIDE_CHECK = """
import sys

from gco.enablement_overrides import EnablementOverrideError, route_enablement_overrides

try:
    route_enablement_overrides(sys.argv[1:])
except EnablementOverrideError as exc:
    sys.exit(str(exc))
"""


def verify_enablement_overrides(repo_root: str | Path) -> int:
    """Check GCO_DEMO_ENABLE against gco/enablement_overrides.py in ``repo_root``.

    That module is the authority ``gco stacks deploy-all --enable`` validates
    against. The deploy and destroy recorders get this check from the CLI,
    which rejects an unknown name before any AWS call, but the live-demo
    recorder only reads the variable for section detection, so a typo would
    silently skip the very section the operator set out to record, after the
    deploy already ran. Checking here keeps that failure loud and early.

    Returns 0 when the names are valid or the variable is unset or empty, 2
    when no interpreter is available to run the check (so a broken setup is
    not reported as an invalid name), and the check's status otherwise. An
    invalid name is reported as one line, not a traceback, because it shows up
    inside preflight output.
    """
    requested = os.environ.get("GCO_DEMO_ENABLE", "")
    if not requested:
        return 0
    if not sys.executable:
        err("python3 is required to validate GCO_DEMO_ENABLE.")
        return 2
    if not os.path.isdir(repo_root):
        err(f"Unable to validate GCO_DEMO_ENABLE: {repo_root} is not a directory.")
        return 1
    return run([sys.executable, "-c", _OVERRIDE_CHECK, requested], cwd=repo_root)


def detect_features(cdk: str | Path = "cdk.json") -> Features:
    """The optional features cdk.json enables, plus those GCO_DEMO_ENABLE names.

    The override only turns a feature on, matching the CDK context semantics:
    a feature an operator enabled stays enabled whatever the variable says.
    """
    document = load_cdk_json(cdk)
    enabled = {
        name: jq_text(lookup(document, ("context", *path, "enabled")), "false") == "true"
        for name, path in FEATURE_FLAGS.items()
    }
    return Features(**{name: on or demo_feature_forced(name) for name, on in enabled.items()})


def detect_region(cdk: str | Path = "cdk.json") -> str:
    """GCO_DEMO_REGION, else the first regional deployment region (us-east-1 by default)."""
    region = os.environ.get("GCO_DEMO_REGION")
    if region:
        return region
    return cdk_text(cdk, ("context", "deployment_regions", "regional", 0), "us-east-1")


def detect_endpoint_access(cdk: str | Path = "cdk.json") -> str:
    """The EKS endpoint access mode in cdk.json (PRIVATE by default)."""
    return cdk_text(cdk, ("context", "eks_cluster", "endpoint_access"), "PRIVATE")


def project_name(cdk: str | Path) -> str:
    """The project name in cdk.json (gco by default)."""
    return cdk_text(cdk, ("context", "project_name"), "gco")


# ── ARN helpers ──────────────────────────────────────────────────────────────
# The same assumed-role transformation scripts/setup-cluster-access.sh performs.


def is_assumed_role(arn: str) -> bool:
    """True for an STS assumed-role ARN."""
    return ":assumed-role/" in arn


_ASSUMED_ROLE = re.compile(r".*:assumed-role/([^/]*)/.*")


def extract_role_name(arn: str) -> str:
    """The role name in an assumed-role ARN; any other line is returned unchanged.

    ``arn:aws:sts::123456789012:assumed-role/MyRole/session-name`` gives ``MyRole``.
    """
    return "\n".join(_ASSUMED_ROLE.sub(r"\1", line) for line in arn.split("\n"))


def build_role_arn(role_name: str, account_id: str) -> str:
    """``arn:aws:iam::<account_id>:role/<role_name>``."""
    return f"arn:aws:iam::{account_id}:role/{role_name}"


# ── Recording guards ─────────────────────────────────────────────────────────

#: The fonts agg renders a cast with. agg's text renderer (resvg/usvg) takes the
#: first family that exists and does no per-glyph fallback down the list the
#: way a GUI text engine does, so Menlo comes first: it has every character the
#: scripts print (box drawing, arrows, geometric shapes and the dingbats ✓ ✗ ⚠
#: ▸). A codepoint Menlo lacks (colour-emoji pictographs from CDK output such
#: as ✨ and ✅, or ℹ) would fall through to ``.LastResort`` and render as a
#: tofu box. That is fixed upstream rather than with more fonts: every cast goes
#: through ``strip_emoji_from_cast`` before ``render_gif``, which maps the known
#: offenders to monochrome equivalents Menlo has. DEMO_FONT_FAMILY overrides
#: the list for a font with real coverage of those codepoints.
DEMO_FONT_FAMILY_DEFAULT = "Menlo,Monaco,Courier New"

#: The six generated legacy recording artifacts. A guarded recording may leave
#: these dirty, so deploy, live-demo and destroy can be captured one after the
#: other from one checkout; every other path must stay clean.
LEGACY_RECORDING_ARTIFACTS = (
    "demo/deploy.cast",
    "demo/deploy.gif",
    "demo/live_demo.cast",
    "demo/live_demo.gif",
    "demo/destroy.cast",
    "demo/destroy.gif",
)

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_ACCOUNT_ID_SHAPE = re.compile(r"[0-9]{12}")


def verify_recording_git_state(repo_root: str | Path, *allowed_dirty: str) -> int:
    """With GCO_EXPECTED_GIT_SHA set, require that exact commit and a clean checkout.

    Only the paths in ``allowed_dirty`` (the recorder outputs) may be modified or
    untracked. That lets a destroy recording follow a deploy recording before
    their generated artifacts are committed, while still proving the source
    tree matches the CI-green commit. Returns 0 when the variable is unset.
    """
    expected = os.environ.get("GCO_EXPECTED_GIT_SHA", "")
    if not expected:
        return 0
    if len(expected) != 40 or not set(expected) <= _HEX_DIGITS:
        err("GCO_EXPECTED_GIT_SHA must be a full 40-character hexadecimal SHA.")
        return 1
    status, actual = capture(["git", "-C", str(repo_root), "rev-parse", "HEAD"])
    if status != 0:
        err(f"Unable to resolve git HEAD in {repo_root}.")
        return 1
    if actual.lower() != expected.lower():
        err("Git HEAD does not match GCO_EXPECTED_GIT_SHA.")
        return 1
    status, dirty = capture(
        ["git", "-C", str(repo_root), "status", "--porcelain=v1", "--untracked-files=all"],
        stderr=None,
    )
    if status != 0:
        err(f"Unable to inspect git worktree state in {repo_root}.")
        return 1
    unexpected: list[str] = []
    for line in dirty.split("\n"):
        path = line[3:]
        source, destination = "", path
        if " -> " in path:
            # Porcelain v1 shows a rename as `source -> destination`. Both
            # paths must be allowed: accepting only the destination would let
            # a recorder delete or move arbitrary tracked source files.
            source = path.split(" -> ", 1)[0]
            destination = path.rsplit(" -> ", 1)[1]
        unexpected.extend(
            candidate
            for candidate in (source, destination)
            if candidate and candidate not in allowed_dirty
        )
    if unexpected:
        err(f"Unexpected dirty paths for guarded recording: {', '.join(unexpected)}")
        return 1
    return 0


def verify_recording_aws_account() -> int:
    """With GCO_EXPECTED_ACCOUNT_ID set, require STS to report exactly that account.

    Runs before a recorder can change any infrastructure. Returns 0 when the
    variable is unset.
    """
    expected = os.environ.get("GCO_EXPECTED_ACCOUNT_ID", "")
    if not expected:
        return 0
    if not _ACCOUNT_ID_SHAPE.fullmatch(expected):
        err("GCO_EXPECTED_ACCOUNT_ID must contain exactly 12 digits.")
        return 1
    status, actual = capture(
        ["aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text"]
    )
    if status != 0:
        err("Unable to resolve the active AWS account through STS.")
        return 1
    if actual != expected:
        err("Active AWS account does not match GCO_EXPECTED_ACCOUNT_ID.")
        return 1
    return 0


def verify_legacy_live_recording_authorization(repo_root: str | Path) -> int:
    """The fail-closed gate of the three publishable legacy recordings.

    The caller must acknowledge live mutations (GCO_RECORDING_LIVE=1) and bind
    the session to one reviewed commit and one authorized AWS account. Only the
    six generated legacy artifacts may be dirty; every source and Autopilot
    path must be clean.
    """
    if os.environ.get("GCO_RECORDING_LIVE") != "1":
        err("Set GCO_RECORDING_LIVE=1 to acknowledge live AWS/Kubernetes mutations.")
        return 1
    if not os.environ.get("GCO_EXPECTED_GIT_SHA"):
        err("GCO_EXPECTED_GIT_SHA is required for a live legacy recording.")
        return 1
    if not os.environ.get("GCO_EXPECTED_ACCOUNT_ID"):
        err("GCO_EXPECTED_ACCOUNT_ID is required for a live legacy recording.")
        return 1
    if verify_recording_git_state(repo_root, *LEGACY_RECORDING_ARTIFACTS) != 0:
        return 1
    return 1 if verify_recording_aws_account() != 0 else 0


def verify_recording_kube_context(cluster_name: str, region: str) -> int:
    """Require the active kubectl server to be the EKS endpoint of ``cluster_name``.

    The endpoint is resolved through the same AWS identity that passed the
    account guard. An exact endpoint match keeps namespace-wide cleanup from
    reaching an unrelated but otherwise healthy cluster in another account or
    context.
    """
    status, expected = capture(
        [
            "aws",
            "eks",
            "describe-cluster",
            "--name",
            cluster_name,
            "--region",
            region,
            "--query",
            "cluster.endpoint",
            "--output",
            "text",
        ]
    )
    if status != 0:
        err("Unable to resolve the expected EKS endpoint for recording.")
        return 1
    status, current = capture(
        ["kubectl", "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"]
    )
    if status != 0:
        err("Unable to resolve the active kubectl server.")
        return 1
    expected = expected.removesuffix("/")
    current = current.removesuffix("/")
    if not expected or expected == "None" or current != expected:
        err("Active kubectl context does not match the authorized GCO EKS cluster.")
        return 1
    return 0


def remove_file(path: str | Path) -> None:
    """``rm -f``: remove a file; a missing one is not an error."""
    with suppress(FileNotFoundError):
        os.unlink(path)


class LegacyRecordingLock:
    """A lock that serializes the legacy recorders across linked worktrees.

    The lock is a fixed hard link beneath Git's common directory, so it covers
    every worktree of the repository without dirtying any checkout. Each
    process writes a private owner file, then links it to the fixed lock path,
    which is atomic. Both paths are recorded before anything is created, so a
    handled signal can clean up safely before, during or right after the
    acquisition without touching another process's lock. A SIGKILL can still
    leave the lock behind, failing closed for the operator to inspect.
    """

    def __init__(self) -> None:
        self.lock_file = ""
        self.owner_file = ""

    def acquire(self, repo_root: str | Path) -> int:
        """Take the lock for ``repo_root``; 1 with a message when that is impossible."""
        status, git_common = capture(["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"])
        if status != 0:
            err("Unable to resolve the Git common directory for recording lock.")
            return 1
        if not git_common.startswith("/"):
            git_common = f"{repo_root}/{git_common}"
        if not os.path.isdir(git_common):
            err("Unable to canonicalize the Git common directory for recording lock.")
            return 1
        lock_file = f"{os.path.realpath(git_common)}/gco-legacy-recording.lock"
        owner_file = f"{lock_file}.owner.{os.getpid()}.{random.randint(0, 32767)}"  # nosec B311  # a name, not a secret
        self.lock_file = lock_file
        self.owner_file = owner_file
        try:
            descriptor = os.open(owner_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as owner:
                owner.write(f"pid={os.getpid()}\nrepo={repo_root}\n")
        except OSError:
            self.lock_file = ""
            self.owner_file = ""
            err(f"Unable to create recording lock owner file: {owner_file}.")
            return 1
        try:
            os.link(owner_file, lock_file)
        except OSError:
            remove_file(owner_file)
            self.lock_file = ""
            self.owner_file = ""
            err(f"Another legacy demo recorder holds {lock_file}.")
            return 1
        return 0

    def release(self) -> int:
        """Drop the lock if this process holds it, and its owner file; 1 on failure."""
        lock_file, owner_file = self.lock_file, self.owner_file
        if not lock_file or not owner_file:
            return 0
        if _same_file(owner_file, lock_file):
            try:
                remove_file(lock_file)
            except OSError:
                err(f"Unable to release legacy recording lock: {lock_file}")
                return 1
        if os.path.exists(owner_file):
            try:
                remove_file(owner_file)
            except OSError:
                err(f"Unable to remove recording lock owner file: {owner_file}")
                return 1
        self.lock_file = ""
        self.owner_file = ""
        return 0


def _same_file(first: str, second: str) -> bool:
    """Both paths exist and are the same file (the shell's ``-e a && -e b && a -ef b``)."""
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


# ── Cast passes ──────────────────────────────────────────────────────────────
# A cast is NDJSON: a header object, then one event array per line. Output
# events are `[time, "o", text]`.

ACCOUNT_ID = re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])")
ACCESS_KEY_ID = re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])")
ACCOUNT_ID_PLACEHOLDER = "000000000000"
ACCESS_KEY_ID_PLACEHOLDER = "REDACTED_AWS_ACCESS_KEY_ID"

_Edit = tuple[int, int, str]
_Patterns = list[tuple[re.Pattern[str], str]]


def _home_path_pattern() -> re.Pattern[str] | None:
    """The absolute $HOME as a pattern; None for an unset, relative or root home.

    The home directory names the recording user. Only the exact prefix folds
    to ``~``: a sibling such as /home/name2 is a different path.
    """
    home = os.environ.get("HOME", "").rstrip("/")
    if home.startswith("/") and len(home) > 1:
        return re.compile(re.escape(home) + r"(?![A-Za-z0-9_.-])")
    return None


def _redaction_patterns() -> _Patterns:
    patterns: _Patterns = [
        (ACCOUNT_ID, ACCOUNT_ID_PLACEHOLDER),
        (ACCESS_KEY_ID, ACCESS_KEY_ID_PLACEHOLDER),
    ]
    home = _home_path_pattern()
    if home is not None:
        patterns.append((home, "~"))
    return patterns


def _redactions(text: str, patterns: _Patterns) -> list[_Edit]:
    edits = [
        (match.start(), match.end(), replacement)
        for pattern, replacement in patterns
        for match in pattern.finditer(text)
    ]
    edits.sort(key=lambda edit: (edit[0], edit[1]))
    return edits


def _redact_text(text: str, patterns: _Patterns) -> str:
    edits = _redactions(text, patterns)
    parts: list[str] = []
    cursor = 0
    for start, end, replacement in edits:
        if start < cursor:
            continue
        parts.extend((text[cursor:start], replacement))
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _redact_value(value: Any, patterns: _Patterns) -> Any:
    if isinstance(value, str):
        return _redact_text(value, patterns)
    if isinstance(value, list):
        return [_redact_value(item, patterns) for item in value]
    if isinstance(value, dict):
        return {key: _redact_value(item, patterns) for key, item in value.items()}
    return value


def _mapped_offset(position: int, edits: list[_Edit]) -> int:
    source_cursor = 0
    output_cursor = 0
    for start, end, replacement in edits:
        if position <= start:
            return output_cursor + position - source_cursor
        output_cursor += start - source_cursor
        if position < end:
            # A replacement spanning event boundaries goes to the event in
            # which the sensitive value began; later fragments become empty.
            return output_cursor + len(replacement)
        output_cursor += len(replacement)
        source_cursor = end
    return output_cursor + position - source_cursor


def _read_cast_documents(path: Path) -> list[Any]:
    """The cast's documents; a blank line is an error, as it is not valid NDJSON."""
    documents = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            raise ValueError(f"blank line {line_number} is not valid cast NDJSON")
        documents.append(json.loads(line))
    return documents


def _is_output_event(document: Any) -> bool:
    return isinstance(document, list) and len(document) >= 3 and document[1] == "o"


def sanitize_cast(cast_file: str | Path) -> None:
    """Redact AWS identifiers and the home directory from a cast, in place.

    Account-ID-shaped values become 000000000000, AKIA/ASIA access-key IDs
    become REDACTED_AWS_ACCESS_KEY_ID, and the absolute $HOME prefix folds back
    to ``~`` (agent TUIs print the absolute working directory in their status
    bars, which would otherwise publish the recording user's login name).

    The account heuristic is deliberately broad: unrelated standalone 12-digit
    values are redacted too. Over-redaction is safer than letting an account ID
    into a published cast or the GIF rendered from it.

    A missing file is skipped (a recording can fail before writing one).
    SKIP_SANITIZE=1 skips the pass, only for debugging a local recording; such
    an artifact must never be committed or distributed. A cast that is not
    valid NDJSON raises ValueError.
    """
    if os.environ.get("SKIP_SANITIZE") == "1":
        return
    if not os.path.isfile(cast_file):
        return
    path = Path(cast_file)
    patterns = _redaction_patterns()
    documents = _read_cast_documents(path)

    output_events = []
    for index, document in enumerate(documents):
        if _is_output_event(document):
            if not isinstance(document[2], str):
                raise ValueError(f"output event {index + 1} has a non-string payload")
            output_events.append(document)
        else:
            documents[index] = _redact_value(document, patterns)

    # Redact each payload first, so a complete identifier cannot be hidden by
    # adjacent event content that turns it into one longer alphanumeric run.
    for event in output_events:
        event[2] = _redact_text(event[2], patterns)

    # Then redact the concatenated rendered terminal, so identifiers split by
    # asciinema's event boundaries cannot evade either pattern.
    source = "".join(event[2] for event in output_events)
    edits = _redactions(source, patterns)
    rendered = _redact_text(source, patterns)
    offset = 0
    for event in output_events:
        start = offset
        offset += len(event[2])
        event[2] = rendered[_mapped_offset(start, edits) : _mapped_offset(offset, edits)]

    serialized = "\n".join(
        json.dumps(document, ensure_ascii=False, separators=(",", ":")) for document in documents
    )
    path.write_text(serialized + ("\n" if documents else ""), encoding="utf-8")


def _string_values(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _string_values(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _string_values(item)


def verify_cast_sanitized(cast_file: str | Path) -> int:
    """Check the sanitizer's postcondition independently; 1 when anything remains.

    The all-zero account placeholder is allowed; every other standalone
    12-digit value, every AKIA/ASIA access-key ID and every absolute $HOME path
    fails. The matched values are counted, never printed. The check reads the
    decoded content, not the raw JSON: each output payload, the reconstructed
    output stream (which catches identifiers split across events) and every
    other string in the cast. A missing file fails; SKIP_SANITIZE=1 skips the
    check along with the redaction. A cast that is not valid NDJSON raises
    ValueError.
    """
    if os.environ.get("SKIP_SANITIZE") == "1":
        return 0
    if not os.path.isfile(cast_file):
        err(f"Cannot verify missing cast file: {cast_file}")
        return 1
    home_path = _home_path_pattern()
    documents = _read_cast_documents(Path(cast_file))

    output_payloads: list[str] = []
    non_output_strings: list[str] = []
    for index, document in enumerate(documents):
        if _is_output_event(document):
            if not isinstance(document[2], str):
                raise ValueError(f"output event {index + 1} has a non-string payload")
            output_payloads.append(document[2])
            non_output_strings.extend(_string_values(document[:2]))
            non_output_strings.extend(_string_values(document[3:]))
        else:
            non_output_strings.extend(_string_values(document))

    texts = [*output_payloads, "".join(output_payloads), *non_output_strings]
    account_ids = [
        match.group(0)
        for text in texts
        for match in ACCOUNT_ID.finditer(text)
        if match.group(0) != ACCOUNT_ID_PLACEHOLDER
    ]
    access_key_ids = [match.group(0) for text in texts for match in ACCESS_KEY_ID.finditer(text)]
    home_paths = [
        match.group(0)
        for text in texts
        for match in (home_path.finditer(text) if home_path else ())
    ]
    if account_ids or access_key_ids or home_paths:
        err(
            "Cast sanitization verification failed: "
            f"{len(account_ids)} account-ID pattern(s), "
            f"{len(access_key_ids)} access-key-ID pattern(s), "
            f"{len(home_paths)} home-directory path(s) remain."
        )
        return 1
    return 0


#: Codepoints Menlo cannot render, and what replaces them before agg runs.
#: agg's resvg/usvg text renderer falls back to the system tofu font
#: (``.LastResort``) rather than down the family list, and colour-emoji fonts
#: do not help because they are bitmap (sbix/COLR) fonts usvg cannot use.
EMOJI_SINGLE = {
    0x2139: "i",  # ℹ INFORMATION SOURCE: Menlo has no glyph
    0x2705: "\u2713",  # ✅ WHITE HEAVY CHECK MARK -> ✓, which Menlo has
    0x2728: "*",  # ✨ SPARKLES: Menlo has no glyph
}
#: Multi-character substitutions, applied after the single-character pass.
EMOJI_MULTI = {
    "\U0001f4e6": "[pkg]",  # 📦 PACKAGE
    "\U0001f680": ">>",  # 🚀 ROCKET
}


def strip_emoji_from_cast(cast_file: str | Path) -> None:
    """Rewrite the codepoints in ``EMOJI_SINGLE`` and ``EMOJI_MULTI``, in place.

    A missing file is skipped. SKIP_EMOJI_STRIP=1 skips the pass, for a font
    chain that renders every character.
    """
    if os.environ.get("SKIP_EMOJI_STRIP") == "1":
        return
    if not os.path.isfile(cast_file):
        return
    path = Path(cast_file)
    text = path.read_text(encoding="utf-8").translate(EMOJI_SINGLE)
    for source, replacement in EMOJI_MULTI.items():
        text = text.replace(source, replacement)
    path.write_text(text, encoding="utf-8")


def render_gif(
    cast_file: str | Path,
    gif_file: str | Path,
    speed: str,
    theme: str,
    cols: str,
    rows: str,
) -> int:
    """Render a cast to a GIF with agg and the shared font chain; agg's status."""
    font_family = os.environ.get("DEMO_FONT_FAMILY") or DEMO_FONT_FAMILY_DEFAULT
    status = run(
        [
            "agg",
            "--speed",
            speed,
            "--theme",
            theme,
            "--font-family",
            font_family,
            "--font-size",
            "14",
            "--cols",
            cols,
            "--rows",
            rows,
            str(cast_file),
            str(gif_file),
        ]
    )
    if status == 127:
        err("agg: command not found")
    return status


# ── Recording publication ────────────────────────────────────────────────────


def _try_remove(path: str) -> bool:
    """``rm -f`` that reports a failure instead of raising it."""
    try:
        remove_file(path)
    except OSError as exc:
        err(str(exc))
        return False
    return True


class RecordingPublication:
    """Publishes a cast and its GIF as a pair, restoring the previous pair on failure.

    Two files cannot be switched with one POSIX rename. The attributes describe
    the short interval in which one final path may already be switched and the
    other not; the recorders' exit handling calls ``rollback``, so every handled
    failure restores the complete previous pair (or removes both new outputs
    when there was no previous pair). Each individual rename stays atomic.
    """

    def __init__(self) -> None:
        self.in_progress = False
        self.complete = False
        self.stage_dir = ""
        self.cast_file = ""
        self.gif_file = ""
        self.cast_backup = ""
        self.gif_backup = ""
        self.had_cast = False
        self.had_gif = False

    @staticmethod
    def _restore(backup: str, final: str, restore: str) -> bool:
        """Copy ``backup`` to ``restore`` on the same filesystem, then rename it over ``final``.

        The backup itself stays, so an interrupted or failed restoration can be
        retried by the exit handling.
        """
        with suppress(OSError):
            remove_file(restore)
        try:
            shutil.copy2(backup, restore)
            os.replace(restore, final)
        except OSError as exc:
            err(str(exc))
            return False
        return True

    def rollback(self) -> int:
        """Restore both final paths to their state before ``publish``; 1 on failure.

        The transaction stays active until both paths are restored, so a later
        call can retry.
        """
        if not self.in_progress:
            return 0
        self.complete = False
        status = 0
        if self.had_cast:
            if not self._restore(
                self.cast_backup, self.cast_file, f"{self.stage_dir}/.restore-cast"
            ):
                status = 1
        elif not _try_remove(self.cast_file):
            status = 1
        if self.had_gif:
            if not self._restore(self.gif_backup, self.gif_file, f"{self.stage_dir}/.restore-gif"):
                status = 1
        elif not _try_remove(self.gif_file):
            status = 1
        if status == 0:
            self.in_progress = False
        return status

    def _abandon(self) -> int:
        """Roll back after a failed step; the status ``publish`` returns."""
        if self.rollback() != 0:
            err("Recording publication failed and rollback could not complete.")
        return 1

    def publish(self, staged_cast: str, staged_gif: str, final_cast: str, final_gif: str) -> int:
        """Move a prepared cast (and GIF) into place; 0 when both final paths switched.

        An empty ``staged_gif`` means the final GIF must end up absent
        (SKIP_GIF mode). Existing finals are copied aside before either is
        changed, and an ordinary failure rolls both paths back; the recorders'
        signal handling covers an interruption between the steps.
        """
        if self.in_progress:
            err("A recording publication transaction is already active.")
            return 1
        if not os.path.isfile(staged_cast):
            err(f"Cannot publish missing staged cast: {staged_cast}")
            return 1
        if staged_gif and not os.path.isfile(staged_gif):
            err(f"Cannot publish missing staged GIF: {staged_gif}")
            return 1
        if os.path.isdir(final_cast) or os.path.isdir(final_gif):
            err("Recording publication destinations must be files.")
            return 1

        stage_dir = os.path.dirname(staged_cast) or "."
        cast_backup = f"{stage_dir}/.previous-cast"
        gif_backup = f"{stage_dir}/.previous-gif"
        for leftover in (".previous-cast", ".previous-gif", ".restore-cast", ".restore-gif"):
            remove_file(f"{stage_dir}/{leftover}")

        # The transaction is not marked active until both backups are complete:
        # an interruption before that leaves the final paths untouched.
        had_cast = os.path.exists(final_cast)
        had_gif = os.path.exists(final_gif)
        try:
            if had_cast:
                shutil.copy2(final_cast, cast_backup)
            if had_gif:
                shutil.copy2(final_gif, gif_backup)
        except OSError as exc:
            err(str(exc))
            return 1

        self.stage_dir = stage_dir
        self.cast_file = final_cast
        self.gif_file = final_gif
        self.cast_backup = cast_backup
        self.gif_backup = gif_backup
        self.had_cast = had_cast
        self.had_gif = had_gif
        self.complete = False
        self.in_progress = True

        try:
            os.replace(staged_cast, final_cast)
            if staged_gif:
                os.replace(staged_gif, final_gif)
            else:
                remove_file(final_gif)
        except OSError as exc:
            err(str(exc))
            return self._abandon()

        # Both final paths have switched. A handled signal before in_progress is
        # cleared restores both old files; after it, the new pair is consistent.
        self.complete = True
        self.in_progress = False
        return 0


# ── Recorder machinery ───────────────────────────────────────────────────────


class Preflight:
    """Prints preflight checks as pass, fail or warning lines and counts them."""

    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.warnings = 0

    def ok(self, message: str) -> None:
        out(f"  {STYLE.green}{STYLE.bold}✓{STYLE.reset} {message}")
        self.passed += 1

    def fail(self, message: str, fix: str) -> None:
        out(f"  {STYLE.red}{STYLE.bold}✗{STYLE.reset} {message}")
        out(f"    {STYLE.dim}Fix: {fix}{STYLE.reset}")
        self.failed += 1

    def warn(self, message: str, hint: str) -> None:
        out(f"  {STYLE.yellow}{STYLE.bold}!{STYLE.reset} {message}")
        out(f"    {STYLE.dim}{hint}{STYLE.reset}")
        self.warnings += 1

    def print_results(self) -> None:
        """The totals between two rules."""
        out(f"  {STYLE.dim}{RESULTS_RULE}{STYLE.reset}")
        out(
            f"  {STYLE.bold}Results:{STYLE.reset}  {STYLE.green}{self.passed} passed{STYLE.reset}"
            f"  {STYLE.red}{self.failed} failed{STYLE.reset}"
            f"  {STYLE.yellow}{self.warnings} warnings{STYLE.reset}"
        )
        out(f"  {STYLE.dim}{RESULTS_RULE}{STYLE.reset}")


#: The signals a demo or recorder handles; each ends it with status 128 + N.
HANDLED_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


def _exit_on_signal(signum: int, frame: FrameType | None) -> None:
    del frame
    raise DemoExit(128 + signum)


@contextmanager
def signal_exits() -> Iterator[None]:
    """While the block runs, end it on SIGHUP, SIGINT or SIGTERM with status 128 + N.

    The signal raises DemoExit, so the caller's cleanup runs on the way out.
    The previous handlers are restored afterwards.
    """
    previous = {signum: signal.signal(signum, _exit_on_signal) for signum in HANDLED_SIGNALS}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def ignore_signals() -> None:
    """Ignore the handled signals, so cleanup that has started cannot be cut short."""
    for signum in HANDLED_SIGNALS:
        signal.signal(signum, signal.SIG_IGN)


def available_megabytes(path: str | Path) -> int:
    """Megabytes available to an unprivileged user on ``path``'s filesystem (0 if unknown)."""
    try:
        return shutil.disk_usage(path).free // (1024 * 1024)
    except OSError:
        return 0


def check_disk_space(preflight: Preflight, path: str | Path, hint: str) -> None:
    """Pass with more than 100 MB available, otherwise warn with ``hint``."""
    available = available_megabytes(path)
    if available > 100:
        preflight.ok(f"Disk space: {available} MB available")
    else:
        preflight.warn(f"Low disk space: {available} MB", hint)


def human_size(path: str | Path) -> tuple[int, str]:
    """``du -h <path> | cut -f1``: du's status and the size it prints."""
    status, text = capture(["du", "-h", str(path)], stderr=None)
    size = "\n".join(line.split("\t", 1)[0] for line in text.split("\n")) if text else ""
    return status, size


def remove_tree(path: str) -> bool:
    """``rm -rf``: remove what can be removed; False (after a message) if anything remains."""
    failures: list[BaseException] = []

    def record(function: Any, failed_path: str, exc: BaseException) -> None:
        del function, failed_path
        if not isinstance(exc, FileNotFoundError):
            failures.append(exc)

    shutil.rmtree(path, onexc=record)
    if failures:
        err(f"Unable to remove {path}: {failures[0]}")
        return False
    return True


class RecordingSession:
    """What a legacy recorder must undo on exit: staging, kubeconfig, publication, lock."""

    def __init__(self) -> None:
        self.tmp_dir = ""
        self.kubeconfig = ""
        self.publication = RecordingPublication()
        self.lock = LegacyRecordingLock()

    def cleanup(self, status: int) -> int:
        """The exit handler: returns the status the recorder ends with.

        The credential-bearing kubeconfig goes first, before any rollback can
        fail. If the publication cannot be rolled back, the staging directory is
        kept (and named) so the previous pair can be recovered from it. The
        lock is released either way. Any failure here turns the status into 1.
        """
        ignore_signals()
        if self.kubeconfig:
            removed = [_try_remove(self.kubeconfig), _try_remove(f"{self.kubeconfig}.tmp")]
            if not all(removed):
                err("Unable to remove the staged credential-bearing kubeconfig.")
                status = 1
        rolled_back = self.publication.rollback() == 0
        if not rolled_back:
            err(f"Recording publication rollback failed; preserving staging at {self.tmp_dir}.")
            status = 1
        if self.tmp_dir and rolled_back and not remove_tree(self.tmp_dir):
            status = 1
        if self.lock.release() != 0:
            status = 1
        return status


def recording_repo_root(script_file: str) -> str:
    """The checkout a recorder records: GCO_RECORDING_REPO_ROOT, else the script's own.

    The tests point the variable at a disposable fixture repository so the
    tracked recorder runs in place against it; unset, every path is the
    checkout the script lives in.
    """
    script_dir = os.path.dirname(os.path.abspath(script_file))
    root = os.path.abspath(
        os.environ.get("GCO_RECORDING_REPO_ROOT") or os.path.join(script_dir, "..")
    )
    if not os.path.isdir(root):
        err(f"The checkout to record does not exist: {root}")
        raise DemoExit(1)
    return root


def env_or(name: str, default: str) -> str:
    """``${NAME:-default}``."""
    return os.environ.get(name) or default


def cli_importable(repo_root: str) -> bool:
    """True when this interpreter imports the checkout's ``cli.main`` (its output shows)."""
    probe = "from cli.main import main; assert callable(main)"
    return run([sys.executable, "-c", probe], cwd=repo_root) == 0


def check_enablement_overrides(preflight: Preflight, repo_root: str, fix: str) -> None:
    """The GCO_DEMO_ENABLE preflight line of the legacy recorders."""
    status = verify_enablement_overrides(repo_root)
    requested = os.environ.get("GCO_DEMO_ENABLE", "")
    if status == 0 and requested:
        preflight.ok(f"Run-scoped enablement overrides valid ({requested})")
    elif status == 0:
        preflight.ok("No run-scoped overrides (cdk.json defaults apply)")
    elif status == 2:
        preflight.fail(
            "Cannot validate GCO_DEMO_ENABLE",
            "python3 must be available to check the requested names",
        )
    else:
        preflight.fail("GCO_DEMO_ENABLE names an unknown feature or chart", fix)


def print_preflight_verdict(preflight: Preflight) -> None:
    """The results block; a failed preflight ends the recorder with status 1."""
    out()
    preflight.print_results()
    if preflight.failed > 0:
        out()
        out(f"  {STYLE.red}{STYLE.bold}Fix the issues above before recording.{STYLE.reset}")
        raise DemoExit(1)


def check_cast_passes(raw_cast: str, verified_message: str, stripped_message: str) -> None:
    """Sanitize, verify and normalize a staged cast; a cast that fails ends the recorder."""
    sanitize_cast(raw_cast)
    if verify_cast_sanitized(raw_cast) != 0:
        raise DemoExit(1)
    out(verified_message)
    strip_emoji_from_cast(raw_cast)
    out(stripped_message)


def publish_pair(
    session: RecordingSession, raw_cast: str, raw_gif: str, cast_file: str, gif_file: str
) -> None:
    """Publish the staged pair (``raw_gif`` empty: cast only) and print what was published."""
    status = session.publication.publish(raw_cast, raw_gif, cast_file, gif_file)
    if status != 0:
        raise DemoExit(status)
    out(f"✓ Recording pair published: {cast_file}")
    out(f"  Size: {human_size(cast_file)[1]}")
    if raw_gif:
        out(f"✓ GIF published: {gif_file}")
        out(f"  Size: {human_size(gif_file)[1]}")


def recorded_command(wrapper_variable: str = "GCO_RECORDING_WRAPPER") -> str:
    """The ``--command`` asciinema runs: this interpreter on the wrapper the variable names.

    The wrapper path reaches the shell through the environment, so no path is
    quoted into the command line.
    """
    return f'{shlex.quote(sys.executable)} "${wrapper_variable}"'


def run_recorder(record: Any) -> int:
    """Run ``record(session)`` with the legacy recorders' signal, error and exit handling.

    SIGHUP, SIGINT and SIGTERM end the recording with 129, 130 and 143; an
    ordinary filesystem error ends it with 1 after its message. Either way, and
    on success, ``RecordingSession.cleanup`` decides the final status.
    """
    session = RecordingSession()
    status = 1
    with signal_exits():
        try:
            status = record(session)
        except DemoExit as stop:
            status = stop.code
        except OSError as exc:
            err(str(exc))
            status = 1
        finally:
            status = session.cleanup(status)
    return status


@dataclass(frozen=True)
class StackRecording:
    """What distinguishes the deploy recorder from the destroy recorder."""

    #: ``deploy`` or ``destroy``: the command is ``stacks <verb>-all`` and the
    #: outputs are ``demo/<verb>.cast`` and ``demo/<verb>.gif``.
    verb: str
    #: The recorder's title line.
    title: str
    default_cols: str
    default_rows: str
    default_speed: str
    #: The dimmed line shown before recording, about how long the run takes.
    duration_note: str
    #: The alt text of the README embed line.
    embed_title: str


#: The wrapper asciinema runs for a stack recording: it changes into the
#: checkout, exports the recording width and replaces itself with the CLI.
#: Everything it needs arrives through the environment.
_STACK_WRAPPER = '''"""The command a GCO {verb} recording runs (written by demo/lib_demo.py)."""

import os
import sys

os.chdir(os.environ["REPO_ROOT"])
os.environ["COLUMNS"] = os.environ["GCO_RECORDING_COLUMNS"]
command = [sys.executable, "-m", "cli.main", "stacks", {subcommand!r}, "-y"]
# GCO_DEMO_ENABLE reaches the CLI as one --enable value, so the deploy and the
# live demo are driven by one knob, and the destroy evaluates the same app.
enable = os.environ.get("GCO_DEMO_ENABLE", "")
if enable:
    command += ["--enable", enable]
os.execv(sys.executable, command)
'''


def record_stack(spec: StackRecording, script_file: str) -> int:
    """Record ``python3 -m cli.main stacks <verb>-all -y`` and publish the cast and GIF."""
    return run_recorder(lambda session: _record_stack(spec, script_file, session))


def _record_stack(spec: StackRecording, script_file: str, session: RecordingSession) -> int:
    repo_root = recording_repo_root(script_file)
    demo_dir = f"{repo_root}/demo"
    setup_colors()
    cast_file = f"{demo_dir}/{spec.verb}.cast"
    gif_file = f"{demo_dir}/{spec.verb}.gif"
    cols = env_or("DEMO_COLS", spec.default_cols)
    rows = env_or("DEMO_ROWS", spec.default_rows)
    speed = env_or("DEMO_SPEED", spec.default_speed)
    theme = env_or("DEMO_THEME", "monokai")
    render_existing = env_or("RENDER_EXISTING", "0")
    skip_gif = os.environ.get("SKIP_GIF") == "1"

    preflight = Preflight()
    out(f"=== {spec.title} ===")
    out()
    out(f"  {STYLE.bold}Preflight Check{STYLE.reset}")
    out()
    # GIF rendering is required unless the run explicitly produces a cast only.
    if not skip_gif:
        if shutil.which("agg"):
            preflight.ok("agg installed")
        elif render_existing == "1":
            preflight.fail(
                "agg is required for RENDER_EXISTING=1",
                f"Install agg; the existing {spec.verb} GIF will be preserved",
            )
        else:
            preflight.warn("agg not installed — will produce .cast only", "brew install agg")
            skip_gif = True
    if os.environ.get("SKIP_SANITIZE") == "1":
        preflight.fail(
            "SKIP_SANITIZE is not allowed for publishable recordings",
            "Unset SKIP_SANITIZE so verification remains fail-closed",
        )
    if render_existing == "0":
        if shutil.which("asciinema"):
            preflight.ok("asciinema installed")
        else:
            preflight.fail("asciinema not installed", "brew install asciinema")
        if cli_importable(repo_root):
            preflight.ok("Repository GCO CLI module importable")
        else:
            preflight.fail(
                "Repository GCO CLI module is not importable",
                "Install this checkout's Python dependencies before recording",
            )
        if os.path.isfile(f"{repo_root}/cdk.json"):
            preflight.ok("cdk.json found")
        else:
            preflight.fail("cdk.json not found", "Run from repo root")
        check_enablement_overrides(
            preflight,
            repo_root,
            f"Use names from gco/enablement_overrides.py (see gco stacks {spec.verb}-all --help)",
        )
        if verify_legacy_live_recording_authorization(repo_root) == 0:
            preflight.ok("Live consent, Git SHA, and AWS account guards verified")
        else:
            preflight.fail(
                "Live recording authorization failed",
                "Set GCO_RECORDING_LIVE, GCO_EXPECTED_GIT_SHA, and GCO_EXPECTED_ACCOUNT_ID",
            )
    elif render_existing == "1":
        if os.path.isfile(cast_file):
            preflight.ok(f"Existing {spec.verb} cast found for offline rendering")
        else:
            preflight.fail(
                f"Existing {spec.verb} cast not found",
                "Record once with guarded live mode before using RENDER_EXISTING=1",
            )
    else:
        preflight.fail(
            "RENDER_EXISTING must be 0 or 1",
            "Use RENDER_EXISTING=1 only for offline re-rendering",
        )
    check_disk_space(preflight, demo_dir, "Free up space")
    print_preflight_verdict(preflight)

    if session.lock.acquire(repo_root) != 0:
        return 1
    # Raw outputs are staged beside the finals, so each publishing rename stays
    # on one filesystem; the tracked pair is untouched until both are ready.
    session.tmp_dir = tempfile.mkdtemp(prefix=f".{spec.verb}-recording.", dir=demo_dir)
    raw_cast = f"{session.tmp_dir}/{spec.verb}.cast"
    raw_gif = f"{session.tmp_dir}/{spec.verb}.gif"
    wrapper = f"{session.tmp_dir}/run.py"

    if render_existing == "1":
        out(f"Re-rendering verified {spec.verb} cast ({cols}x{rows}, speed={speed}x)...")
        shutil.copy2(cast_file, raw_cast)
    else:
        enable = os.environ.get("GCO_DEMO_ENABLE", "")
        command = f"python3 -m cli.main stacks {spec.verb}-all -y"
        if enable:
            command = f"{command} --enable {enable}"
        out()
        out(f"Recording {spec.verb} ({cols}x{rows})...")
        out(f"Output: {cast_file}")
        out()
        out(f"  {STYLE.yellow}{STYLE.bold}This will run {command}{STYLE.reset}")
        out(f"  {STYLE.dim}{spec.duration_note}{STYLE.reset}")
        out()
        Path(wrapper).write_text(
            _STACK_WRAPPER.format(verb=spec.verb, subcommand=f"{spec.verb}-all"),
            encoding="utf-8",
        )
        environment = {
            **os.environ,
            "REPO_ROOT": repo_root,
            "GCO_DEMO_ENABLE": enable,
            "GCO_RECORDING_COLUMNS": cols,
            "GCO_RECORDING_WRAPPER": wrapper,
        }
        rec = ["asciinema", "rec", "--return", "--cols", cols, "--rows", rows, "--overwrite"]
        status = run([*rec, "--command", recorded_command(), raw_cast], env=environment)
        if status != 0:
            return status
        out()
        out("✓ Raw recording complete; sanitizing before publication")

    # Account and access-key IDs are redacted before anyone can see the cast
    # or the GIF made from it.
    check_cast_passes(
        raw_cast,
        "✓ Cast sanitized and verified (AWS account/access-key IDs redacted)",
        "✓ Tofu-triggering codepoints stripped (ℹ→i, ✅→✓, ✨→*, 📦→[pkg], 🚀→>>)",
    )
    # The GIF renders from the sanitized staging cast before either artifact is
    # published, so a failed render leaves the tracked pair untouched.
    if not skip_gif:
        out()
        out(f"Converting to GIF (speed={speed}x, theme={theme})...")
        status = render_gif(raw_cast, raw_gif, speed, theme, cols, rows)
        if status != 0:
            return status
    publish_pair(session, raw_cast, "" if skip_gif else raw_gif, cast_file, gif_file)

    out()
    out("=== Done ===")
    out()
    out("Files:")
    out(f"  {cast_file}")
    if not skip_gif:
        out(f"  {gif_file}")
    out()
    out(f"To replay:       asciinema play {cast_file}")
    out(f"To record again:  re-run {sys.argv[0]} from the exact guarded checkout")
    out()
    out("Embed in README:")
    out(f"  ![{spec.embed_title}](demo/{spec.verb}.gif)")
    return 0
