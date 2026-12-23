#!/usr/bin/env python3
"""Boot the real ``gco autopilot`` session of one engine to the credential boundary.

Drives ``gco autopilot`` end to end the way a first-time user does and checks
that the session gets to the last point reachable without real AWS
credentials. ``integration:autopilot:{claude-code,codex,opencode}-boot`` run
it, one engine each, so every engine goes through the same phases:

1. ``gco autopilot --print-config`` resolves the session plan from this
   checkout (the in-tree gco MCP server and the curated companion registry),
   and the shared autopilot CI contract (``autopilot_ci_contract.py``)
   validates it.
2. Every local server in the plan is pre-warmed: its exact launch recipe runs
   with stdin closed, which a stdio MCP server treats as a client disconnect.
   That resolves and installs every uvx/npx package (with a log per server)
   and warms the caches, so the session below does not race package managers
   against the engine's per-server connection timeout. The recipes run in
   parallel, each for up to ``PREWARM_SECONDS``; a server that does not exit
   on EOF is stopped then, which still counts as launched.
3. ``gco autopilot -y -- --version`` exercises autopilot's own install path:
   find the binary missing, npm-install the pinned release, find it again,
   write the session config and exec the binary, which ``--version`` makes
   exit at once. The written config must name the planned servers.
4. The session boots for real with fabricated, fail-closed credentials, and
   the probe reads the engine's own logs for the markers of each step up to
   AWS rejecting the signed request, the one step a runner without
   credentials cannot pass:

   claude-code
       ``-- --debug -p``: every server ``Successfully connected``, the
       Bedrock dispatch with the shipped default model, and ``API error ...
       403``, polled from claude's debug log until all appear.
   codex
       ``-- exec`` with ``RUST_LOG=info``: the session's ``mcp_servers`` list
       names every server, an MCP initialize handshake, the default model,
       the Bedrock Runtime ``/openai/v1/responses`` endpoint and ``Turn
       error: ... 401 ... security token``. Codex races MCP start-up against
       the first turn, so the per-server proof is the pre-warm plus the
       session's configured list.
   opencode
       First ``-- mcp list``, which must show every planned server
       ``connected`` (OpenCode logs MCP servers only when they fail), then
       ``-- run --print-logs``: the generated config loaded, the Bedrock
       dispatch for the build agent, the title agent on the same model (the
       ``small_model`` pin) and the SigV4 rejection. ``Could not load
       credentials from any providers`` fails the probe: that is what a
       config pinning an AWS profile over the exported keys looks like.

The markers come from the pinned engine releases (``cli/autopilot.py``'s
``CLAUDE_CODE_VERSION``, ``CODEX_VERSION`` and ``OPENCODE_VERSION``). A pin
bump can rephrase them; the failure names each missing marker so the bump
can refresh them here.

Requirements: ``gco`` (this checkout, installed with the ``mcp`` extra), node
and the pinned npm (``use_pinned_npm.py``; OpenCode's install needs npm 11.5
or later for ``--allow-scripts``) and ``uvx``. The engine binary must not be
installed, because the probe exists to prove autopilot installs it. Evidence
(the printed and written configs, a log per pre-warmed server, the session
logs and claude's debug logs) goes under
``$RUNNER_TEMP/autopilot-<engine>-boot-probe`` for the job's artifact.

Usage::

    python3 .github/scripts/autopilot_boot_probe.py \\
      --engine <claude-code|codex|opencode> [--boot-timeout SECONDS]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess  # nosec B404 - fixed argv, never a shell string
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
#: The shared autopilot CI contract: the facts and checks every autopilot job
#: asserts against, derived from the production modules.
CONTRACT = Path(__file__).resolve().with_name("autopilot_ci_contract.py")
#: How long each launch recipe may run while it pre-warms.
PREWARM_SECONDS = 240
#: How long a stopped process group gets between SIGTERM and SIGKILL.
STOP_GRACE_SECONDS = 10
#: How often the claude session's debug log is read for its markers.
POLL_SECONDS = 5
#: Exit statuses that mean a launch recipe could not be run at all, the
#: convention of env, timeout and container runtimes: 125 the launcher itself
#: failed, 126 not executable, 127 not found.
CANNOT_RUN = frozenset({125, 126, 127})
PROMPT = "Reply with the single word OK."

#: Fabricated static keys: syntactically valid, so they win the AWS SDK
#: credential chain ahead of every file and role source, and useless, so no
#: request they sign can succeed. The key id is assembled at runtime so secret
#: scanners never see a contiguous key-shaped literal in the tree.
FAKE_ACCESS_KEY_ID = "AKIA" + "00000000000fake0"
FAKE_SECRET_ACCESS_KEY = "0" * 40
#: Credential sources that could otherwise outrank or replace those keys.
CREDENTIAL_SOURCES = (
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "AWS_ROLE_ARN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
)

ANSI_COLOUR = re.compile(r"\x1b\[[0-9;]*m")


class ProbeFailed(Exception):
    """A phase failed; the message says how."""


def say(text: str = "") -> None:
    print(text, flush=True)


def passed(text: str) -> None:
    say(f"✓ {text}")


def show_tail(path: Path, lines: int, title: str) -> None:
    """Print the last ``lines`` lines of ``path`` under a heading."""
    say(f"── {title} ({path}) ──")
    with contextlib.suppress(FileNotFoundError):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]:
            say(line)


def fail_closed_environment(base: Mapping[str, str], config_dir: Path) -> dict[str, str]:
    """The environment of every child: fabricated keys and no other credential source.

    The probe must never reach Bedrock with usable credentials, even if the job
    around it one day exports some, so the file and instance-metadata sources
    are switched off as well. Autopilot writes its session config under
    ``config_dir`` instead of ``~/.gco/autopilot``.
    """
    environment = {key: value for key, value in base.items() if key not in CREDENTIAL_SOURCES}
    environment.update(
        {
            "AWS_ACCESS_KEY_ID": FAKE_ACCESS_KEY_ID,
            "AWS_SECRET_ACCESS_KEY": FAKE_SECRET_ACCESS_KEY,
            "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_CONFIG_FILE": os.devnull,
            "AWS_EC2_METADATA_DISABLED": "true",
            "GCO_AUTOPILOT_CONFIG_DIR": str(config_dir),
        }
    )
    return environment


def signal_group(process: subprocess.Popen[bytes], number: signal.Signals) -> None:
    """Send ``number`` to the process group ``process`` leads, if any of it is left.

    A group with no live member answers ESRCH, or EPERM on macOS while its
    members are unreaped zombies; either way there is nothing left to signal.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, number)


def stop(process: subprocess.Popen[bytes]) -> None:
    """Stop ``process`` and everything it started; it leads its own session."""
    process.poll()  # reap a leader that already exited, so only live members are signalled
    signal_group(process, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=STOP_GRACE_SECONDS)
    signal_group(process, signal.SIGKILL)
    process.wait()


def run_bounded(
    command: Sequence[str], seconds: float, log: Path, environment: Mapping[str, str]
) -> int | None:
    """Run ``command`` with stdin closed and its output in ``log``.

    Returns its exit status, or None when it was still running after
    ``seconds`` and was stopped. Raises OSError when it cannot start.
    """
    with log.open("wb") as sink:
        process = subprocess.Popen(  # nosec B603 - fixed argv, never a shell string
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            env=dict(environment),
            cwd=REPO_ROOT,
            start_new_session=True,
        )
    try:
        status = process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        stop(process)
        return None
    # Whatever it started and left behind goes with it.
    signal_group(process, signal.SIGKILL)
    return status


@dataclass(frozen=True)
class Recipe:
    """How the plan launches one local MCP server."""

    name: str
    command: tuple[str, ...]
    environment: dict[str, str] = field(default_factory=dict)

    def __str__(self) -> str:
        assignments = [f"{key}={shlex.quote(value)}" for key, value in self.environment.items()]
        return " ".join([*assignments, shlex.join(self.command)])


def claude_servers(text: str) -> dict[str, Any]:
    return dict(json.loads(text)["mcpServers"])


def codex_servers(text: str) -> dict[str, Any]:
    return dict(tomllib.loads(text)["mcp_servers"])


def opencode_servers(text: str) -> dict[str, Any]:
    return dict(json.loads(text)["mcp"])


def split_recipe(name: str, entry: Mapping[str, Any]) -> Recipe:
    """Claude Code and Codex entries: a command, its args, and env."""
    command = [entry["command"], *entry.get("args", [])]
    environment = entry.get("env", {})
    return Recipe(name, tuple(map(str, command)), {k: str(v) for k, v in environment.items()})


def opencode_recipe(name: str, entry: Mapping[str, Any]) -> Recipe:
    """OpenCode entries: one command list, and environment instead of env."""
    environment = entry.get("environment", {})
    return Recipe(
        name, tuple(map(str, entry["command"])), {k: str(v) for k, v in environment.items()}
    )


@dataclass(frozen=True)
class Engine:
    """What differs between the engines; every phase but the session is shared."""

    name: str  # the contract's and gco autopilot's --engine value
    binary: str
    servers: Callable[[str], dict[str, Any]]  # a config's servers by name
    recipe: Callable[[str, Mapping[str, Any]], Recipe]
    verify: tuple[str, ...]  # the contract check, with the config path after its first word
    config_label: str
    print_config: str  # the printed plan's file name
    written_config: str  # where autopilot writes the config, under GCO_AUTOPILOT_CONFIG_DIR
    written_label: str
    boot_timeout: int  # seconds the session may take, by default
    session: Callable[[Probe], None]

    @property
    def flags(self) -> tuple[str, ...]:
        """gco autopilot's engine selection; Claude Code is the default, and a first-time user gives none."""
        return () if self.name == "claude-code" else ("--engine", self.name)

    def recipes(self, config: Path) -> list[Recipe]:
        """The launch recipe of every local server, by name; remote companions have none."""
        servers = self.servers(config.read_text(encoding="utf-8"))
        return [
            self.recipe(name, entry)
            for name, entry in sorted(servers.items())
            if "url" not in entry
        ]


class Probe:
    """One boot probe of one engine; the phases run in order and raise ProbeFailed."""

    def __init__(self, engine: Engine, work: Path, boot_timeout: int) -> None:
        self.engine = engine
        self.work = work
        self.boot_timeout = boot_timeout
        self.config_dir = work / "config"
        self.environment = fail_closed_environment(os.environ, self.config_dir)
        self.generated = work / engine.print_config
        self.written = self.config_dir / engine.written_config
        self.session_log = work / "session.log"
        self.session: subprocess.Popen[bytes] | None = None
        self.pin = ""
        self.model = ""
        self.servers: list[str] = []

    def run(self) -> None:
        self.preflight()
        self.resolve_plan()
        self.prewarm()
        self.install()
        self.engine.session(self)
        say()
        say(f"autopilot {self.engine.name} boot probe: PASS")

    def which(self, tool: str) -> str | None:
        return shutil.which(tool, path=self.environment.get("PATH"))

    def gco(self, *arguments: str) -> list[str]:
        return ["gco", "autopilot", *self.engine.flags, *arguments]

    def contract(self, *arguments: str) -> str:
        """What the contract prints for ``arguments``; it runs with this interpreter."""
        completed = subprocess.run(  # nosec B603 - fixed argv, never a shell string
            [sys.executable, str(CONTRACT), *arguments],
            env=self.environment,
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            raise ProbeFailed(f"the autopilot CI contract failed: {' '.join(arguments)}")
        return completed.stdout.strip()

    def preflight(self) -> None:
        for tool in ("gco", "npm", "uvx"):
            if self.which(tool) is None:
                raise ProbeFailed(f"required tool missing: {tool}")
        installed = self.which(self.engine.binary)
        if installed:
            raise ProbeFailed(
                f"{self.engine.binary} is already installed at {installed} — this probe must "
                "exercise autopilot's own install path"
            )
        self.pin = self.contract("pin", "--engine", self.engine.name)
        self.model = self.contract("default-model", "--engine", self.engine.name)
        passed(f"preflight OK (pin {self.pin}, default model {self.model})")

    def resolve_plan(self) -> None:
        """Phase 1: the session plan this checkout resolves to, checked by the contract."""
        with self.generated.open("wb") as sink:
            printed = subprocess.run(  # nosec B603 - fixed argv, never a shell string
                self.gco("--print-config"),
                env=self.environment,
                cwd=REPO_ROOT,
                stdout=sink,
                check=False,
            )
        if printed.returncode != 0:
            raise ProbeFailed(
                f"{shlex.join(self.gco('--print-config'))} exited {printed.returncode}"
            )
        check, *options = self.engine.verify
        verified = subprocess.run(  # nosec B603 - fixed argv, never a shell string
            [sys.executable, str(CONTRACT), check, str(self.generated), *options],
            env=self.environment,
            cwd=REPO_ROOT,
            check=False,
        )
        if verified.returncode != 0:
            raise ProbeFailed(
                f"generated {self.engine.config_label} failed the shared autopilot CI contract"
            )
        self.servers = self.contract("expected-servers").split()
        if len(self.servers) < 2:
            raise ProbeFailed(
                f"contract lists {len(self.servers)} servers; expected the gco server plus companions"
            )
        passed(f"session plan resolves: {len(self.servers)} MCP servers ({' '.join(self.servers)})")

    def prewarm(self) -> None:
        """Phase 2: every local server's launch recipe runs once, all at the same time."""
        recipes = self.engine.recipes(self.generated)
        logs = self.work / "prewarm"
        logs.mkdir(parents=True, exist_ok=True)
        say(
            f"pre-warming {len(recipes)} launch recipes in parallel, each for up to {PREWARM_SECONDS}s"
        )

        def launch(recipe: Recipe) -> int | OSError | None:
            environment = {**self.environment, **recipe.environment}
            try:
                return run_bounded(
                    recipe.command, PREWARM_SECONDS, logs / f"{recipe.name}.log", environment
                )
            except OSError as error:
                return error

        with ThreadPoolExecutor(max_workers=max(len(recipes), 1)) as pool:
            outcomes = list(pool.map(launch, recipes))
        failures = 0
        for recipe, outcome in zip(recipes, outcomes, strict=True):
            if outcome is None:
                # The package resolved, installed and booted, and the server
                # simply does not exit on EOF; its handshake is the engine's
                # job in the session.
                passed(f"pre-warm {recipe.name}: launched and ran until the warm-up timeout")
            elif outcome == 0:
                passed(f"pre-warm {recipe.name}: launched and exited on stdin EOF")
            elif isinstance(outcome, int) and outcome not in CANNOT_RUN:
                # Any other exit on EOF is the server's own business: it
                # launched, which is all warming needs.
                passed(f"pre-warm {recipe.name}: launched and exited on stdin EOF (rc {outcome})")
            else:
                failures += 1
                show_tail(logs / f"{recipe.name}.log", 200, f"pre-warm log of {recipe.name}")
                reason = f"exit {outcome}" if isinstance(outcome, int) else str(outcome)
                print(
                    f"✗ pre-warm {recipe.name}: launch recipe failed ({reason}): {recipe}",
                    file=sys.stderr,
                    flush=True,
                )
        if failures:
            raise ProbeFailed(f"{failures} companion launch recipe(s) failed to start at all")

    def install(self) -> None:
        """Phase 3: autopilot installs the pinned binary and execs it with the session config."""
        command = self.gco("-y", "--", "--version")
        completed = subprocess.run(  # nosec B603 - fixed argv, never a shell string
            command,
            env=self.environment,
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            check=False,
        )
        output = completed.stdout.strip()
        (self.work / "version-probe.log").write_text(completed.stdout, encoding="utf-8")
        binary = self.engine.binary
        if completed.returncode != 0:
            raise ProbeFailed(f"{shlex.join(command)} exited {completed.returncode}: {output}")
        if self.pin not in output:
            raise ProbeFailed(
                f"autopilot exec'd {binary}, but its --version output does not carry the pin "
                f"{self.pin}: {output}"
            )
        if self.which(binary) is None:
            raise ProbeFailed(f"autopilot reported an install but {binary} is not on PATH")
        passed(f"autopilot installed the pin and exec'd {binary} {self.pin}")
        if not self.written.is_file():
            raise ProbeFailed(
                f"autopilot did not write {self.engine.written_label} to {self.written}"
            )
        planned, written = self.server_names(self.generated), self.server_names(self.written)
        if planned != written:
            raise ProbeFailed(f"planned {sorted(planned)} != written {sorted(written)}")
        passed(f"written {self.engine.written_label} matches the printed plan ({self.written})")

    def server_names(self, config: Path) -> set[str]:
        try:
            return set(self.engine.servers(config.read_text(encoding="utf-8")))
        except (KeyError, TypeError, ValueError) as error:
            raise ProbeFailed(f"cannot read the MCP servers of {config}: {error!r}") from error

    def bounded_session(self, log: Path, *arguments: str, **environment: str) -> int:
        """Run a session command that ends by itself; its exit status, or a failure on the budget."""
        say(
            f"booting the full session (budget {self.boot_timeout}s): "
            f"{shlex.join(self.gco('--', *arguments[:1]))} ..."
        )
        status = run_bounded(
            self.gco("--", *arguments), self.boot_timeout, log, {**self.environment, **environment}
        )
        if status is None:
            show_tail(log, 50, "session stdout/stderr")
            raise ProbeFailed(
                f"session still running after {self.boot_timeout}s — it never reached "
                f"{self.engine.binary}'s own exit"
            )
        return status

    def collect_evidence(self) -> None:
        """Stop a session still running, and keep claude's debug logs for the artifact.

        claude writes them under a hidden directory the artifact upload would skip.
        """
        if self.session is not None:
            stop(self.session)
        debug_logs = sorted((Path.home() / ".claude" / "debug").glob("*.txt"))
        if debug_logs:
            kept = self.work / "claude-debug"
            kept.mkdir(parents=True, exist_ok=True)
            for log in debug_logs:
                shutil.copy2(log, kept / log.name)


def claude_missing(logs: str, probe: Probe) -> list[str]:
    """The markers claude's debug log does not show yet."""
    missing = [
        f"mcp-connect:{name}"
        for name in probe.servers
        if f'MCP server "{name}": Successfully connected' not in logs
    ]
    if f"dispatching to bedrock model={probe.model}" not in logs:
        missing.append(f"bedrock-dispatch:{probe.model}")
    if not re.search(r"API error \(attempt [0-9]+/[0-9]+\): 403", logs):
        missing.append("credential-boundary-403")
    return missing


def claude_session(probe: Probe) -> None:
    """Phase 4: claude connects every server and signs a Bedrock request AWS refuses.

    ``gco autopilot`` execs claude, so the process started here is claude. It
    keeps going after the 403 (it retries), so the probe reads claude's debug
    log until every marker is there and then stops it. HOME is new for each
    job, so every log under ~/.claude/debug belongs to this probe.
    """
    debug_dir = Path.home() / ".claude" / "debug"

    def logs() -> str:
        return "".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in sorted(debug_dir.glob("*.txt"))
        )

    say(
        f"booting the full session (budget {probe.boot_timeout}s): "
        f"{shlex.join(probe.gco('--', '--debug', '-p'))} ..."
    )
    with probe.session_log.open("wb") as sink:
        probe.session = subprocess.Popen(  # nosec B603 - fixed argv, never a shell string
            probe.gco("--", "--debug", "-p", PROMPT),
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            env=probe.environment,
            cwd=REPO_ROOT,
            start_new_session=True,
        )
    deadline = time.monotonic() + probe.boot_timeout
    missing = claude_missing(logs(), probe)
    while missing and time.monotonic() < deadline:
        if probe.session.poll() is not None:
            # claude exited before every marker appeared (it gave up its API
            # retries, say): one last look at the logs it left behind.
            missing = claude_missing(logs(), probe)
            break
        time.sleep(POLL_SECONDS)
        missing = claude_missing(logs(), probe)
    if missing:
        show_tail(probe.session_log, 50, "session stdout/stderr")
        say(f"── claude debug logs ({debug_dir}) ──")
        found = sorted(debug_dir.glob("*.txt"))
        for path in found:
            show_tail(path, 100, "claude debug log")
        if not found:
            say("(no debug logs found)")
        raise ProbeFailed(
            f"session did not reach these boot markers within {probe.boot_timeout}s: "
            f"{' '.join(missing)}"
        )
    passed(f"all {len(probe.servers)} MCP servers completed the handshake under claude")
    passed(f"claude dispatched to Bedrock with the shipped default model ({probe.model})")
    passed("AWS rejected the fabricated credentials with 403 — the exact credential boundary")
    say()
    say("MCP connection report:")
    connections = re.findall(
        r'MCP server "[^"]+": Successfully connected \(transport: [a-z]+\) in [0-9]+ms', logs()
    )
    for line in sorted(set(connections)):
        say(f"  {line}")


def require_failure_exit(status: int, probe: Probe) -> None:
    """Fabricated keys must end the session with an error exit."""
    if status == 0:
        raise ProbeFailed(
            "session exited 0 with fabricated credentials — the credential boundary was never enforced"
        )
    passed(f"session ran to {probe.engine.binary}'s own exit after the refusal (rc {status})")


def report_missing(missing: list[str], log: Path) -> None:
    if missing:
        show_tail(log, 80, "session stdout/stderr")
        raise ProbeFailed(f"session did not produce these boot markers: {' '.join(missing)}")


def codex_session(probe: Probe) -> None:
    """Phase 4: codex plans every server, starts MCP, and signs a request Bedrock refuses.

    ``RUST_LOG=info`` puts codex's tracing on stderr: the session-configured
    event with its ``mcp_servers`` list, each MCP initialize handshake, the
    Bedrock Runtime dispatch and the terminal 401. ``codex exec`` retries the
    refused request a bounded number of times and then exits non-zero by
    itself, so the run is awaited.
    """
    status = probe.bounded_session(probe.session_log, "exec", PROMPT, RUST_LOG="info")
    require_failure_exit(status, probe)
    logs = probe.session_log.read_text(encoding="utf-8", errors="replace")
    missing = [
        f"session-config:{name}"
        for name in probe.servers
        if not re.search(rf'mcp_servers="[^"]*\b{re.escape(name)}\b', logs)
    ]
    # rmcp, the MCP client crate codex bundles, logs the handshake as
    # "Service initialized as client" up to 3.6 and "Service started as
    # client" from 3.14 (codex 0.179.0); accept either wording.
    if not re.search(r"Service (?:initialized|started) as client", logs):
        missing.append("mcp-initialize-handshake")
    if f"model={probe.model}" not in logs:
        missing.append(f"bedrock-dispatch:{probe.model}")
    if not re.search(
        r"https://bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com/openai/v1/responses", logs
    ):
        missing.append("bedrock-runtime-endpoint")
    if not re.search(r"Turn error: unexpected status 40[13] .*security token", logs):
        missing.append("credential-boundary-401")
    report_missing(missing, probe.session_log)
    passed(
        f"codex loaded the generated plan: all {len(probe.servers)} servers in the session's "
        "mcp_servers list"
    )
    passed("MCP subsystem live under codex (initialize handshake observed)")
    passed(f"codex dispatched to Bedrock Runtime with the shipped default model ({probe.model})")
    passed("AWS rejected the fabricated credentials — the exact credential boundary")
    # Informational: codex races MCP start-up against the turn, so which
    # servers finish their handshake before the 401 exit varies run to run.
    say()
    say("MCP initialize report (servers' self-reported names):")
    for name in sorted(set(re.findall(r'Implementation \{ name: ("[^"]+")', logs))):
        say(f"  {name}")


def opencode_session(probe: Probe) -> None:
    """Phases 4 and 5: every server connects under opencode, then a session Bedrock refuses.

    ``mcp list`` connects each configured server and prints one status line
    per server (``✓ <name> connected``; ``✗`` failed, ``○`` disabled, ``⚠``
    needs authentication) and a ``<N> server(s)`` trailer, its statuses
    coloured even when stdout is not a terminal. ``run --print-logs`` puts
    opencode's structured log on stderr; it fails the turn on the first
    refused request and exits non-zero by itself, so the run is awaited.
    """
    listing_log = probe.work / "mcp-list.log"
    command = probe.gco("--", "mcp", "list")
    status = run_bounded(command, probe.boot_timeout, listing_log, probe.environment)
    if status != 0:
        show_tail(listing_log, 60, "mcp list output")
        outcome = f"exited {status}" if status is not None else f"ran past {probe.boot_timeout}s"
        raise ProbeFailed(f"{shlex.join(command)} {outcome}")
    listing = ANSI_COLOUR.sub("", listing_log.read_text(encoding="utf-8", errors="replace"))
    missing = [f"mcp-list:{name}" for name in probe.servers if f"✓ {name} connected" not in listing]
    if f"{len(probe.servers)} server(s)" not in listing:
        missing.append("mcp-list:count")
    if re.search(r"(✗|○|⚠) [^ ]+ ", listing):
        missing.append("mcp-list:unhealthy-entry")
    if missing:
        show_tail(listing_log, 60, "mcp list output")
        raise ProbeFailed(
            f"opencode mcp list did not report every planned server connected: {' '.join(missing)}"
        )
    passed(
        f"opencode connected all {len(probe.servers)} planned MCP servers from the generated config"
    )

    status = probe.bounded_session(
        probe.session_log, "run", "--print-logs", "--log-level", "INFO", PROMPT
    )
    require_failure_exit(status, probe)
    logs = probe.session_log.read_text(encoding="utf-8", errors="replace")
    stream = rf"message=stream providerID=amazon-bedrock modelID={re.escape(probe.model)}(\s.*)?"
    missing = []
    if f"loading path={probe.written}" not in logs:
        missing.append("generated-config-loaded")
    if not re.search(stream + "agent=build", logs):
        missing.append(f"bedrock-dispatch:{probe.model}")
    if not re.search(stream + "small=true", logs):
        missing.append(f"small-model-pin:{probe.model}")
    if not re.search(
        "security token included in the request is invalid|UnrecognizedClientException"
        "|InvalidSignatureException",
        logs,
    ):
        missing.append("credential-boundary-sigv4-rejection")
    if "Could not load credentials from any providers" in logs:
        show_tail(probe.session_log, 80, "session stdout/stderr")
        raise ProbeFailed(
            "opencode never used the exported static keys — the generated config bypassed the "
            "SDK credential chain (pinned AWS profile?)"
        )
    report_missing(missing, probe.session_log)
    passed(f"opencode loaded the generated plan ({probe.written})")
    passed(f"opencode dispatched to Bedrock with the shipped default model ({probe.model})")
    passed("title generation stayed on the session model (small_model pin honoured)")
    passed("AWS rejected the fabricated credentials — the exact credential boundary")
    say()
    say("MCP connection report (opencode mcp list):")
    for line in listing.splitlines():
        if "✓ " in line:
            say("  ✓" + line.split("✓", 1)[1])


ENGINES = {
    "claude-code": Engine(
        name="claude-code",
        binary="claude",
        servers=claude_servers,
        recipe=split_recipe,
        verify=("verify-config",),
        config_label="config",
        print_config="print-config.json",
        written_config="mcp.json",
        written_label="session config",
        boot_timeout=300,
        session=claude_session,
    ),
    "codex": Engine(
        name="codex",
        binary="codex",
        servers=codex_servers,
        recipe=split_recipe,
        verify=("verify-codex-config",),
        config_label="Codex config",
        print_config="print-config.toml",
        written_config="codex/config.toml",
        written_label="CODEX_HOME config",
        # Codex's own bounded retries finish in about a minute; the rest
        # covers slow MCP launches on a cold runner without hiding a hang.
        boot_timeout=420,
        session=codex_session,
    ),
    "opencode": Engine(
        name="opencode",
        binary="opencode",
        servers=opencode_servers,
        recipe=opencode_recipe,
        # --no-profile guards the credential chain: with static keys
        # exported, a config that pins an AWS profile makes the SDK skip them.
        verify=("verify-opencode-config", "--no-profile"),
        config_label="OpenCode config",
        print_config="print-config.json",
        written_config="opencode/opencode.json",
        written_label="OPENCODE_CONFIG",
        # OpenCode fails the turn on the first refused request, so this is
        # mostly MCP connection time on a cold runner.
        boot_timeout=420,
        session=opencode_session,
    ),
}


def parse_arguments(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="autopilot_boot_probe.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--engine", required=True, choices=sorted(ENGINES))
    parser.add_argument(
        "--boot-timeout",
        type=int,
        default=None,
        metavar="SECONDS",
        help="how long the session may take (default: 300 for claude-code, 420 otherwise)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(sys.argv[1:] if argv is None else argv)
    engine = ENGINES[arguments.engine]
    base = Path(os.environ.get("RUNNER_TEMP") or tempfile.mkdtemp(prefix="autopilot-boot."))
    work = base / f"autopilot-{engine.name}-boot-probe"
    work.mkdir(parents=True, exist_ok=True)
    probe = Probe(engine, work, arguments.boot_timeout or engine.boot_timeout)
    try:
        probe.run()
    except ProbeFailed as failure:
        print(f"✗ {failure}", file=sys.stderr, flush=True)
        return 1
    finally:
        probe.collect_evidence()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
