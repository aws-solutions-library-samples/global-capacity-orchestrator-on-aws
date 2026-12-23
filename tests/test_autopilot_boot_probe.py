"""`.github/scripts/autopilot_boot_probe.py`: the autopilot boot probe of each engine.

The probe drives the real `gco autopilot`, installs the real engine binary
from npm and boots a real session against Amazon Bedrock, none of which a
unit suite can do. What this suite proves is the probe's own logic, for each
of claude-code, codex and opencode: the phases run in order, every check
fires on the evidence it is meant to fire on, and every failure names what
went wrong. Every external the probe runs is a scripted program on PATH
(`gco`, the `python3`/`uvx`/`npx` launch recipes, `npm`) or, for the shared
CI contract, a scripted stand-in, steered through environment variables:

* `FAKE_INSTALL`: full, wrong-version, no-binary, no-config, other-config,
  unreadable-config, exit-nonzero
* `FAKE_SESSION`: complete, delayed, partial, silent, hang, exit-zero,
  drops-server (codex), credential-chain-bypass (opencode)
* `FAKE_MCP_LIST` (opencode): complete, missing, unhealthy, exit-nonzero, hang
* `FAKE_RMCP_WORDING` (codex): started (rmcp 3.14), initialized (rmcp 3.6)
* `FAKE_PREWARM`: `;`-separated `<recipe substring>=<exit status|hang|stubborn>`
* `FAKE_CONTRACT`: ok, verify-fail, pin-fail, one-server
* `FAKE_PRINT_CONFIG`: ok, exit-nonzero

Also covered: the fail-closed credential environment every child gets, the
evidence kept for the artifact, and that the real contract offers each
check the probe asks of it. The contract itself is tested in
tests/test_autopilot_ci_contract.py.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests._ci_scripts import load_ci_script

probe = load_ci_script("autopilot_boot_probe")
contract = load_ci_script("autopilot_ci_contract")

ENGINES = ("claude-code", "codex", "opencode")
#: Fixture facts. They need not match the real pins, only agree between the
#: scripted contract and the scripted gco.
FACTS = {
    "claude-code": {
        "pin": "2.1.252",
        "model": "global.anthropic.claude-opus-5",
        "binary": "claude",
    },
    "codex": {"pin": "0.152.0", "model": "global.openai.gpt-5.6-sol", "binary": "codex"},
    "opencode": {"pin": "1.19.4", "model": "global.moonshotai.kimi-k9", "binary": "opencode"},
}
SERVERS = ["aws-docs", "deepwiki", "filesystem", "gco", "memory"]

FAKE_CONTRACT = r"""
import json
import os
import sys

arguments = sys.argv[1:]
facts = json.loads(os.environ["FAKE_FACTS"])
mode = os.environ.get("FAKE_CONTRACT", "ok")
engine = arguments[arguments.index("--engine") + 1] if "--engine" in arguments else "claude-code"
with open(os.environ["CONTRACT_CALLS"], "a", encoding="utf-8") as calls:
    calls.write(" ".join(arguments) + "\n")
if arguments[0] == "pin":
    if mode == "pin-fail":
        sys.exit(1)
    print(facts[engine]["pin"])
elif arguments[0] == "default-model":
    print(facts[engine]["model"])
elif arguments[0] == "expected-servers":
    servers = os.environ["FAKE_SERVERS"].split()
    print("\n".join(servers[:1] if mode == "one-server" else servers))
elif mode == "verify-fail":
    sys.stderr.write("contract: generated config lists an unexpected server\n")
    sys.exit(1)
else:
    print(f"autopilot config OK ({arguments[1]})")
"""

FAKE_GCO = r"""
import json
import os
import sys
import time

arguments = sys.argv[1:]
line = " ".join(arguments)
with open(os.environ["GCO_CALLS"], "a", encoding="utf-8") as calls:
    calls.write(line + "\n")
with open(os.environ["GCO_ENVIRONMENTS"], "a", encoding="utf-8") as environments:
    environments.write(json.dumps({k: v for k, v in os.environ.items() if k.startswith(("AWS_", "GCO_AUTOPILOT"))}) + "\n")
if arguments[:1] != ["autopilot"]:
    sys.exit(0)
engine = arguments[arguments.index("--engine") + 1] if "--engine" in arguments else "claude-code"
facts = json.loads(os.environ["FAKE_FACTS"])[engine]
servers = os.environ["FAKE_SERVERS"].split()
session = os.environ.get("FAKE_SESSION", "complete")
here = os.getcwd()


def recipe(name):
    if name == "gco":
        return ["python3", f"{here}/gco_mcp/run_mcp.py"], {}
    if name == "aws-docs":
        return ["uvx", "awslabs.aws-documentation-mcp-server@latest"], {"FASTMCP_LOG_LEVEL": "ERROR"}
    if name == "filesystem":
        return ["npx", "-y", "@modelcontextprotocol/server-filesystem", here], {}
    return ["npx", "-y", f"@modelcontextprotocol/server-{name}"], {}


def render(names):
    remote = {"deepwiki": "https://mcp.deepwiki.com/mcp"}
    if engine == "codex":
        text = f'model = "{facts["model"]}"\nmodel_provider = "bedrock"\n'
        for name in names:
            text += f"\n[mcp_servers.{name}]\n"
            if name in remote:
                text += f"url = {json.dumps(remote[name])}\n"
                continue
            command, environment = recipe(name)
            text += f"command = {json.dumps(command[0])}\nargs = {json.dumps(command[1:])}\n"
            if environment:
                pairs = ", ".join(f"{key} = {json.dumps(value)}" for key, value in environment.items())
                text += f"env = {{ {pairs} }}\n"
        return text
    entries = {}
    for name in names:
        if name in remote:
            entries[name] = {"type": "remote" if engine == "opencode" else "http", "url": remote[name]}
            continue
        command, environment = recipe(name)
        if engine == "opencode":
            entries[name] = {"type": "local", "command": command, "enabled": True, "timeout": 60000}
            if environment:
                entries[name]["environment"] = environment
        else:
            entries[name] = {"command": command[0], "args": command[1:]}
            if environment:
                entries[name]["env"] = environment
    if engine == "opencode":
        model = f"amazon-bedrock/{facts['model']}"
        return json.dumps({"model": model, "small_model": model, "mcp": entries}, indent=2)
    return json.dumps({"mcpServers": entries}, indent=2)


def wait_or_hang():
    if session == "hang":
        time.sleep(60)
    if session == "delayed":
        time.sleep(1)


config_dir = os.environ["GCO_AUTOPILOT_CONFIG_DIR"]
written = {
    "claude-code": "mcp.json",
    "codex": "codex/config.toml",
    "opencode": "opencode/opencode.json",
}[engine]
written = os.path.join(config_dir, written)

if "--print-config" in arguments:
    if os.environ.get("FAKE_PRINT_CONFIG") == "exit-nonzero":
        sys.exit(2)
    print(render(servers))
elif line.endswith("-y -- --version"):
    install = os.environ.get("FAKE_INSTALL", "full")
    version = {"claude-code": f"{facts['pin']} (Claude Code)", "codex": f"codex-cli {facts['pin']}"}.get(
        engine, facts["pin"]
    )
    if install != "no-binary":
        binary = os.path.join(os.environ["FAKE_BIN"], facts["binary"])
        with open(binary, "w", encoding="utf-8") as program:
            program.write(f"#!{sys.executable} -S\nprint({version!r})\n")
        os.chmod(binary, 0o755)
    if install != "no-config":
        os.makedirs(os.path.dirname(written), exist_ok=True)
        with open(written, "w", encoding="utf-8") as config:
            if install == "unreadable-config":
                config.write("{ not a config")
            else:
                config.write(render([s for s in servers if install != "other-config" or s != "memory"]))
    if install == "exit-nonzero":
        print("npm ERR! code E404")
        sys.exit(1)
    print("9.9.9" if install == "wrong-version" else version)
elif " -- --debug -p " in line:
    # The Claude session: claude's own debug log is the evidence.
    wait_or_hang()
    if session == "silent":
        sys.exit(1)
    debug = os.path.join(os.environ["HOME"], ".claude", "debug")
    os.makedirs(debug, exist_ok=True)
    with open(os.path.join(debug, f"session-{os.getpid()}.txt"), "a", encoding="utf-8") as log:
        for name in servers:
            log.write(f'[DEBUG] MCP server "{name}": Successfully connected (transport: stdio) in 12ms\n')
        log.write(f"[DEBUG] dispatching to bedrock model={facts['model']}\n")
        if session != "partial":
            log.write("[DEBUG] API error (attempt 1/10): 403 The security token included in the request is invalid\n")
elif " -- exec " in line:
    # The Codex session: RUST_LOG=info tracing on stderr, then codex's own
    # bounded-retry exit.
    wait_or_hang()
    assert os.environ.get("RUST_LOG") == "info"
    planned = servers[1:] if session == "drops-server" else servers
    sys.stderr.write(f'INFO codex_core: session configured mcp_servers="{", ".join(planned)}"\n')
    if session != "partial":
        # The wording of the rmcp release the pinned codex bundles (3.14);
        # FAKE_RMCP_WORDING=initialized gives the 3.6 wording older pins logged.
        wording = os.environ.get("FAKE_RMCP_WORDING", "started")
        sys.stderr.write(f'INFO rmcp: Service {wording} as client peer_info=Implementation {{ name: "gco", version: "1" }}\n')
        sys.stderr.write(f"INFO codex_core: turn model={facts['model']} provider=bedrock\n")
        sys.stderr.write("INFO reqwest: POST https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/responses\n")
        sys.stderr.write("ERROR codex_core: Turn error: unexpected status 401 Unauthorized: The security token included in the request is invalid\n")
    sys.exit(0 if session == "exit-zero" else 1)
elif line.endswith(" -- mcp list"):
    # OpenCode's listing in its real shape: a frame, one `<icon> <name>
    # <status>` line per server with the status coloured even off-terminal,
    # the recipe beneath it, and a `<N> server(s)` trailer.
    listing = os.environ.get("FAKE_MCP_LIST", "complete")
    if listing == "hang":
        time.sleep(60)
    if listing == "exit-nonzero":
        sys.stderr.write(f"Error: failed to read {written}\n")
        sys.exit(1)
    dim = "\x1b[90m"
    print("┌  MCP Servers\n\x1b[0m\n│")
    count = 0
    for name in servers:
        if listing == "missing" and name == "memory":
            continue
        count += 1
        if listing == "unhealthy" and name == "memory":
            print(f"◇  ✗ {name} {dim}failed\n│    MCP connection closed\n│")
            continue
        print(f"◇  ✓ {name} {dim}connected\n│      {dim}npx -y @modelcontextprotocol/server-{name}\n│")
    print(f"└  {count} server(s)")
elif " -- run " in line:
    # The OpenCode session: --print-logs lines on stderr, then opencode's
    # own failed-turn exit.
    wait_or_hang()
    model = facts["model"]

    def log(level, message):
        sys.stderr.write(f"timestamp=2026-01-01T00:00:00.000Z level={level} run=fake {message}\n")

    log("INFO", f"message=loading path={os.environ['HOME']}/.config/opencode/opencode.json")
    stream = f"message=stream providerID=amazon-bedrock modelID={model} session.id=ses_fake"
    if session == "credential-chain-bypass":
        log("INFO", f"message=loading path={written}")
        log("INFO", f"{stream} small=true agent=title mode=primary")
        sys.stderr.write("Error: Could not load credentials from any providers\n")
    elif session != "partial":
        log("INFO", f"message=loading path={written}")
        log("INFO", f"{stream} small=true agent=title mode=primary")
        log("INFO", f"{stream} small=false agent=build mode=primary")
        sys.stderr.write("Error: undefined: The security token included in the request is invalid.\n")
    sys.exit(0 if session == "exit-zero" else 1)
"""

#: The python3, uvx and npx the launch recipes run: they log the recipe and
#: answer FAKE_PREWARM.
FAKE_LAUNCH = r"""
import os
import signal
import sys
import time

line = " ".join([os.path.basename(sys.argv[0]), *sys.argv[1:]])
with open(os.environ["PREWARM_LAUNCHES"], "a", encoding="utf-8") as launches:
    launches.write(line + "\n")
print(f"fake launch: {line}", flush=True)
for entry in filter(None, os.environ.get("FAKE_PREWARM", "").split(";")):
    pattern, _, outcome = entry.partition("=")
    if pattern in line:
        if outcome == "stubborn":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if outcome in {"hang", "stubborn"}:
            time.sleep(30)
        sys.exit(int(outcome))
"""


def write_program(path: Path, source: str) -> None:
    """An executable Python program; -S skips site-packages, which these never need."""
    path.write_text(f"#!{sys.executable} -S\n{source}", encoding="utf-8")
    path.chmod(0o755)


@dataclass
class World:
    bin_dir: Path
    home: Path
    runner_temp: Path
    files: Path

    def lines(self, name: str) -> list[str]:
        path = self.files / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def work(self, engine: str) -> Path:
        return self.runner_temp / f"autopilot-{engine}-boot-probe"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    bin_dir, home, runner_temp, files = (
        tmp_path / name for name in ("bin", "home", "runner-temp", "files")
    )
    for directory in (bin_dir, home, runner_temp, files):
        directory.mkdir()
    write_program(bin_dir / "gco", FAKE_GCO)
    for launcher in ("python3", "uvx", "npx"):
        write_program(bin_dir / launcher, FAKE_LAUNCH)
    write_program(bin_dir / "npm", "")
    contract_program = files / "contract.py"
    contract_program.write_text(FAKE_CONTRACT, encoding="utf-8")
    # Only the scripted programs are on PATH, so an engine binary installed
    # on the machine running the suite cannot leak in.
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setenv("FAKE_BIN", str(bin_dir))
    monkeypatch.setenv("FAKE_FACTS", json.dumps(FACTS))
    monkeypatch.setenv("FAKE_SERVERS", " ".join(SERVERS))
    for name, file in (
        ("GCO_CALLS", "gco-calls"),
        ("GCO_ENVIRONMENTS", "gco-environments"),
        ("CONTRACT_CALLS", "contract-calls"),
        ("PREWARM_LAUNCHES", "prewarm-launches"),
    ):
        monkeypatch.setenv(name, str(files / file))
    monkeypatch.setattr(probe, "CONTRACT", contract_program)
    monkeypatch.setattr(probe, "PREWARM_SECONDS", 2)
    monkeypatch.setattr(probe, "STOP_GRACE_SECONDS", 0.5)
    monkeypatch.setattr(probe, "POLL_SECONDS", 0.05)
    return World(bin_dir, home, runner_temp, files)


def boot(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    engine: str,
    *options: str,
    **steer: str,
) -> tuple[int, str]:
    """Run the probe for ``engine`` with the fakes steered by ``steer``; its status and output."""
    for variable, value in steer.items():
        monkeypatch.setenv(variable, value)
    status = probe.main(["--engine", engine, "--boot-timeout", "15", *options])
    captured = capfd.readouterr()
    return status, captured.out + captured.err


engines = pytest.mark.parametrize("engine", ENGINES)


class TestEveryEngine:
    @engines
    def test_the_whole_probe_passes_when_every_phase_produces_its_evidence(
        self,
        engine: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        status, output = boot(monkeypatch, capfd, engine)
        facts = FACTS[engine]
        assert status == 0, output
        for expected in (
            f"✓ preflight OK (pin {facts['pin']}, default model {facts['model']})",
            f"✓ session plan resolves: 5 MCP servers ({' '.join(SERVERS)})",
            "pre-warming 4 launch recipes in parallel, each for up to 2s",
            "✓ pre-warm gco: launched and exited on stdin EOF",
            f"✓ autopilot installed the pin and exec'd {facts['binary']} {facts['pin']}",
            "matches the printed plan",
            f"autopilot {engine} boot probe: PASS",
        ):
            assert expected in output
        flags = [] if engine == "claude-code" else ["--engine", engine]
        calls = world.lines("gco-calls")
        assert calls[0] == " ".join(["autopilot", *flags, "--print-config"])
        assert calls[1] == " ".join(["autopilot", *flags, "-y", "--", "--version"])
        # The remote companion has no recipe; every local one ran as planned.
        launches = sorted(world.lines("prewarm-launches"))
        assert launches == sorted(
            [
                f"python3 {probe.REPO_ROOT}/gco_mcp/run_mcp.py",
                "uvx awslabs.aws-documentation-mcp-server@latest",
                f"npx -y @modelcontextprotocol/server-filesystem {probe.REPO_ROOT}",
                "npx -y @modelcontextprotocol/server-memory",
            ]
        )
        work = world.work(engine)
        for evidence in ("version-probe.log", "session.log", "prewarm/gco.log"):
            assert (work / evidence).is_file()
        assert "fake launch: python3" in (work / "prewarm" / "gco.log").read_text()
        check, *options = probe.ENGINES[engine].verify
        printed = work / probe.ENGINES[engine].print_config
        verified = [call for call in world.lines("contract-calls") if call.startswith("verify-")]
        assert verified == [" ".join([check, str(printed), *options])]

    @engines
    def test_every_child_gets_the_fabricated_keys_and_no_other_credential_source(
        self,
        engine: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("AWS_PROFILE", "real-profile")
        monkeypatch.setenv("AWS_SESSION_TOKEN", "real-token")
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "real-bearer")
        status, output = boot(monkeypatch, capfd, engine)
        assert status == 0, output
        environments = [json.loads(line) for line in world.lines("gco-environments")]
        assert environments
        for environment in environments:
            assert environment["AWS_ACCESS_KEY_ID"].startswith("AKIA")
            assert len(environment["AWS_ACCESS_KEY_ID"]) == 20
            assert environment["AWS_SECRET_ACCESS_KEY"] == "0" * 40
            assert environment["AWS_SHARED_CREDENTIALS_FILE"] == os.devnull
            assert environment["AWS_CONFIG_FILE"] == os.devnull
            assert environment["AWS_EC2_METADATA_DISABLED"] == "true"
            assert environment["GCO_AUTOPILOT_CONFIG_DIR"] == str(world.work(engine) / "config")
            for source in probe.CREDENTIAL_SOURCES:
                assert source not in environment
        # The probe never touches its own environment.
        assert os.environ["AWS_PROFILE"] == "real-profile"

    @engines
    def test_pre_warm_outcomes_short_of_a_broken_recipe_all_pass(
        self,
        engine: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        status, output = boot(
            monkeypatch,
            capfd,
            engine,
            FAKE_PREWARM="server-filesystem=hang;server-memory=3;aws-documentation=stubborn",
        )
        assert status == 0, output
        assert "✓ pre-warm filesystem: launched and ran until the warm-up timeout" in output
        assert "✓ pre-warm aws-docs: launched and ran until the warm-up timeout" in output
        assert "✓ pre-warm memory: launched and exited on stdin EOF (rc 3)" in output

    @engines
    def test_launch_recipes_that_cannot_start_fail_the_probe_with_their_logs(
        self,
        engine: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        status, output = boot(
            monkeypatch, capfd, engine, FAKE_PREWARM="aws-documentation=127;server-memory=126"
        )
        assert status == 1
        assert "fake launch: uvx awslabs.aws-documentation-mcp-server@latest" in output
        assert (
            "✗ pre-warm aws-docs: launch recipe failed (exit 127): FASTMCP_LOG_LEVEL=ERROR uvx "
            "awslabs.aws-documentation-mcp-server@latest" in output
        )
        assert "✗ pre-warm memory: launch recipe failed (exit 126)" in output
        assert "✗ 2 companion launch recipe(s) failed to start at all" in output
        assert len(world.lines("gco-calls")) == 1  # the plan, and no install

    def test_a_launcher_missing_from_path_fails_its_recipes(
        self, world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        (world.bin_dir / "npx").unlink()
        status, output = boot(monkeypatch, capfd, "codex")
        assert status == 1
        assert "✗ pre-warm filesystem: launch recipe failed ([Errno 2]" in output
        assert "✗ 2 companion launch recipe(s) failed to start at all" in output

    @engines
    @pytest.mark.parametrize(
        ("install", "failure"),
        [
            pytest.param(
                "wrong-version", "but its --version output does not carry the pin", id="pin"
            ),
            pytest.param("no-binary", "autopilot reported an install but", id="binary"),
            pytest.param("no-config", "autopilot did not write", id="config"),
            pytest.param("other-config", "!= written", id="servers"),
            pytest.param("unreadable-config", "cannot read the MCP servers of", id="unreadable"),
            pytest.param("exit-nonzero", "-y -- --version exited 1: npm ERR! code E404", id="exit"),
        ],
    )
    def test_the_install_path_is_verified(
        self,
        engine: str,
        install: str,
        failure: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        status, output = boot(monkeypatch, capfd, engine, FAKE_INSTALL=install)
        assert status == 1
        assert failure in output
        assert (world.work(engine) / "version-probe.log").is_file()

    @engines
    @pytest.mark.parametrize(
        ("steer", "failure"),
        [
            pytest.param(
                {"FAKE_CONTRACT": "verify-fail"},
                "failed the shared autopilot CI contract",
                id="verify",
            ),
            pytest.param(
                {"FAKE_CONTRACT": "pin-fail"}, "the autopilot CI contract failed: pin", id="pin"
            ),
            pytest.param(
                {"FAKE_CONTRACT": "one-server"},
                "contract lists 1 servers; expected the gco server plus companions",
                id="servers",
            ),
            pytest.param(
                {"FAKE_PRINT_CONFIG": "exit-nonzero"}, "--print-config exited 2", id="print"
            ),
        ],
    )
    def test_the_plan_must_resolve_and_satisfy_the_contract(
        self,
        engine: str,
        steer: dict[str, str],
        failure: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        status, output = boot(monkeypatch, capfd, engine, **steer)
        assert status == 1
        assert failure in output
        assert world.lines("prewarm-launches") == []

    @engines
    def test_preflight_refuses_a_missing_tool_and_a_preinstalled_engine(
        self,
        engine: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        binary = world.bin_dir / FACTS[engine]["binary"]
        write_program(binary, "")
        status, output = boot(monkeypatch, capfd, engine)
        assert status == 1
        assert (
            f"✗ {binary.name} is already installed at {binary} — this probe must exercise "
            "autopilot's own install path" in output
        )
        binary.unlink()
        (world.bin_dir / "uvx").unlink()
        status, output = boot(monkeypatch, capfd, engine)
        assert status == 1
        assert "✗ required tool missing: uvx" in output
        assert world.lines("gco-calls") == []


class TestClaudeCodeSession:
    def test_the_debug_log_is_read_until_every_marker_appears(
        self, world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = boot(monkeypatch, capfd, "claude-code", FAKE_SESSION="delayed")
        assert status == 0, output
        assert "✓ all 5 MCP servers completed the handshake under claude" in output
        assert '  MCP server "memory": Successfully connected (transport: stdio) in 12ms' in output
        kept = list((world.work("claude-code") / "claude-debug").glob("session-*.txt"))
        assert len(kept) == 1

    def test_a_session_that_exits_short_of_a_marker_fails_naming_it(
        self, world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = boot(monkeypatch, capfd, "claude-code", FAKE_SESSION="partial")
        assert status == 1
        assert "── claude debug logs (" in output
        assert "dispatching to bedrock model=global.anthropic.claude-opus-5" in output
        assert (
            "✗ session did not reach these boot markers within 15s: credential-boundary-403"
            in output
        )

    def test_a_session_that_logs_nothing_fails_naming_every_marker(
        self, world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = boot(monkeypatch, capfd, "claude-code", FAKE_SESSION="silent")
        assert status == 1
        assert "(no debug logs found)" in output
        assert "mcp-connect:aws-docs mcp-connect:deepwiki" in output
        assert "bedrock-dispatch:global.anthropic.claude-opus-5 credential-boundary-403" in output

    def test_a_session_still_short_at_the_budget_fails_and_is_stopped(
        self, world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        stopped: list[int] = []
        real_stop = probe.stop

        def recording_stop(process: object) -> None:
            stopped.append(process.pid)  # type: ignore[attr-defined]
            real_stop(process)  # type: ignore[arg-type]

        monkeypatch.setattr(probe, "stop", recording_stop)
        status, output = boot(
            monkeypatch, capfd, "claude-code", "--boot-timeout", "1", FAKE_SESSION="hang"
        )
        assert status == 1
        assert "✗ session did not reach these boot markers within 1s" in output
        assert len(stopped) == 1
        with pytest.raises(ProcessLookupError):
            os.killpg(stopped[0], 0)


class TestCodexSession:
    def test_a_session_still_running_at_the_budget_fails_with_its_log(
        self, world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = boot(
            monkeypatch, capfd, "codex", "--boot-timeout", "1", FAKE_SESSION="hang"
        )
        assert status == 1
        assert "── session stdout/stderr (" in output
        assert "✗ session still running after 1s — it never reached codex's own exit" in output

    @pytest.mark.parametrize(
        ("session", "failure"),
        [
            pytest.param(
                "exit-zero",
                "✗ session exited 0 with fabricated credentials — the credential boundary was "
                "never enforced",
                id="exit-zero",
            ),
            pytest.param(
                "partial",
                "✗ session did not produce these boot markers: mcp-initialize-handshake "
                "bedrock-dispatch:global.openai.gpt-5.6-sol bedrock-runtime-endpoint "
                "credential-boundary-401",
                id="partial",
            ),
            pytest.param(
                "drops-server",
                "✗ session did not produce these boot markers: session-config:aws-docs",
                id="drops-server",
            ),
        ],
    )
    def test_each_missing_piece_of_evidence_fails_the_probe(
        self,
        session: str,
        failure: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        status, output = boot(monkeypatch, capfd, "codex", FAKE_SESSION=session)
        assert status == 1
        assert failure in output

    def test_the_report_lists_the_servers_that_finished_their_handshake(
        self, world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = boot(monkeypatch, capfd, "codex")
        assert status == 0, output
        assert "✓ session ran to codex's own exit after the refusal (rc 1)" in output
        assert 'MCP initialize report (servers\' self-reported names):\n  "gco"' in output

    @pytest.mark.parametrize("wording", ["started", "initialized"])
    def test_either_rmcp_handshake_wording_counts(
        self,
        wording: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        """rmcp 3.14 (codex 0.179.0) logs "started as client" where 3.6 logged "initialized"."""
        status, output = boot(monkeypatch, capfd, "codex", FAKE_RMCP_WORDING=wording)
        assert status == 0, output
        assert "✓ MCP subsystem live under codex (initialize handshake observed)" in output


class TestOpenCodeSession:
    @pytest.mark.parametrize(
        ("listing", "failure"),
        [
            pytest.param(
                "missing",
                "every planned server connected: mcp-list:memory mcp-list:count",
                id="missing",
            ),
            pytest.param("unhealthy", "mcp-list:memory mcp-list:unhealthy-entry", id="unhealthy"),
            pytest.param("exit-nonzero", "-- mcp list exited 1", id="exit"),
            pytest.param("hang", "-- mcp list ran past 1s", id="hang"),
        ],
    )
    def test_mcp_list_must_show_every_planned_server_connected(
        self,
        listing: str,
        failure: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        status, output = boot(
            monkeypatch, capfd, "opencode", "--boot-timeout", "1", FAKE_MCP_LIST=listing
        )
        assert status == 1
        assert "── mcp list output (" in output
        assert failure in output
        assert not any(" -- run " in call for call in world.lines("gco-calls"))

    @pytest.mark.parametrize(
        ("session", "failure"),
        [
            pytest.param("hang", "✗ session still running after 1s", id="hang"),
            pytest.param(
                "exit-zero", "✗ session exited 0 with fabricated credentials", id="exit-zero"
            ),
            pytest.param(
                "partial",
                "✗ session did not produce these boot markers: generated-config-loaded "
                "bedrock-dispatch:global.moonshotai.kimi-k9 small-model-pin:global.moonshotai.kimi-k9 "
                "credential-boundary-sigv4-rejection",
                id="partial",
            ),
            pytest.param(
                "credential-chain-bypass",
                "✗ opencode never used the exported static keys — the generated config bypassed "
                "the SDK credential chain (pinned AWS profile?)",
                id="credential-chain-bypass",
            ),
        ],
    )
    def test_each_missing_piece_of_session_evidence_fails_the_probe(
        self,
        session: str,
        failure: str,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        budget = "1" if session == "hang" else "15"
        status, output = boot(
            monkeypatch, capfd, "opencode", "--boot-timeout", budget, FAKE_SESSION=session
        )
        assert status == 1
        assert failure in output

    def test_the_report_lists_every_connected_server(
        self, world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = boot(monkeypatch, capfd, "opencode")
        assert status == 0, output
        assert "✓ title generation stayed on the session model (small_model pin honoured)" in output
        assert "MCP connection report (opencode mcp list):\n  ✓ aws-docs \x1b" not in output
        assert "MCP connection report (opencode mcp list):\n  ✓ aws-docs connected" in output


class TestEntryPoint:
    @pytest.mark.parametrize("argv", [[], ["--engine", "gemini"]], ids=["no-engine", "unknown"])
    def test_an_engine_is_required(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as stopped:
            probe.main(argv)
        assert stopped.value.code == 2
        assert "usage: autopilot_boot_probe.py" in capsys.readouterr().err

    def test_without_runner_temp_the_evidence_goes_to_a_new_temporary_directory(
        self,
        world: World,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("RUNNER_TEMP")
        monkeypatch.setattr(probe.tempfile, "mkdtemp", lambda prefix: str(tmp_path / "scratch"))
        status, output = boot(monkeypatch, capfd, "codex")
        assert status == 0, output
        assert (tmp_path / "scratch" / "autopilot-codex-boot-probe" / "session.log").is_file()

    @engines
    def test_the_real_contract_offers_every_check_the_probe_asks_of_it(
        self, engine: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        check, *options = probe.ENGINES[engine].verify
        with pytest.raises(SystemExit) as stopped:
            contract.main([check, "--help"])
        assert stopped.value.code == 0
        usage = capsys.readouterr().out
        assert all(option in usage for option in options)
        for question in ("pin", "default-model"):
            assert contract.main([question, "--engine", engine]) == 0
        assert (
            capsys.readouterr().out.split()[0]
            == contract._engine_facts(contract.AutopilotEngine(engine))[0]
        )
