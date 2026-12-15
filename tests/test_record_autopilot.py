"""`demo/record_autopilot.py`, the Autopilot demo recorder, run for all three engines and both modes against a fixture checkout and a scripted TUI.

``main()`` runs in process with GCO_RECORDING_REPO_ROOT at a fixture checkout
that carries a fake ``cli`` package (the repository CLI the recording runs
through its ``gco`` shim), and with asciinema, agg, expect, aws and the engine
binaries faked on an isolated PATH. asciinema really runs the recorder's
driver (a child Python process) and writes a v2 or v3 cast from what it
printed; expect plays a scripted transcript with the markers the live
contract looks for. ``drive`` is also run in process for each session. Covered:
the live Claude, Codex and OpenCode recordings (preflight lines, the exact
asciinema argv, the contract verdict, the sanitizer, the TUI artifact and tofu
passes, the GIF), every plan recording, the engine and mode refusals, every
preflight failure in one pass, the per-engine install hints and companion
rules, an abandoned TUI, a missing answer, a permission dialog, a leaked
credential, an abnormal v3 exit, a failed render, a signal, and the temporary
files removed on every way out. The expect drivers are pinned in
tests/test_cli_autopilot.py, and the two post-recording passes' parity with
the Bash implementation in tests/test_demo_cast_passes.py.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests._demo_scripts import (
    DEMO_DIR,
    FAKE_AGG,
    fake_cli_package,
    isolated_path,
    load_demo_script,
    no_sleep_site,
    write_program,
)

lib = load_demo_script("lib_demo")
autopilot = load_demo_script("record_autopilot")

#: asciinema for the Autopilot recorder: logs its argv to $ASCIINEMA_ARGV,
#: runs the --command through sh capturing what it prints, and writes a v2 cast
#: (or a v3 one with FAKE_CAST_VERSION=3, ending in an exit event of
#: FAKE_CAST_EXIT) carrying that output.
FAKE_ASCIINEMA = r"""
import json, os, subprocess, sys
args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("asciinema 2.4.0")
    sys.exit(0)
with open(os.environ["ASCIINEMA_ARGV"], "w", encoding="utf-8") as argv:
    argv.write("\n".join(args) + "\n")
command, output, index = "", "", 1
while index < len(args):
    if args[index] == "--command":
        command = args[index + 1]
        index += 2
    elif args[index] in ("--cols", "--rows", "--idle-time-limit"):
        index += 2
    elif args[index] in ("--return", "--overwrite"):
        index += 1
    else:
        output = args[index]
        index += 1
child = subprocess.run(["/bin/sh", "-c", command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
text = child.stdout.decode("utf-8", "replace")
with open(output, "w", encoding="utf-8") as cast:
    if os.environ.get("FAKE_CAST_VERSION", "2") == "3":
        cast.write(json.dumps({"version": 3, "term": {"cols": 110, "rows": 30}}) + "\n")
        cast.write(json.dumps([0.5, "o", "\x1b[H"]) + "\n")
        cast.write(json.dumps([0.5, "o", text], ensure_ascii=False) + "\n")
        cast.write(json.dumps([0.1, "x", os.environ.get("FAKE_CAST_EXIT", "0")]) + "\n")
    else:
        cast.write(json.dumps({"version": 2, "width": 110, "height": 30}) + "\n")
        cast.write(json.dumps([0.5, "o", "\x1b[H"]) + "\n")
        cast.write(json.dumps([1.0, "o", text], ensure_ascii=False) + "\n")
sys.exit(child.returncode)
"""

#: expect: plays the transcript of the TUI the script it was given drives.
#: FAKE_EXPECT_EXIT ends it with that status, FAKE_EXPECT_ANSWER=stalled leaves
#: the answer out, FAKE_EXPECT_LEAK=1 echoes the secret access key, and
#: FAKE_EXPECT_PERMISSION=1 shows OpenCode's permission dialog.
FAKE_EXPECT = r"""
import os, sys
script = sys.argv[2] if len(sys.argv) > 2 else ""
text = open(script, encoding="utf-8").read() if os.path.isfile(script) else ""
answered = os.environ.get("FAKE_EXPECT_ANSWER", "answered") == "answered"
if "--engine codex" in text:
    print("Working\nCalling gco.find_docs\nCalled gco.find_docs\nCalled gco.read_resource")
    if answered:
        print("gco jobs submit-sqs job.yaml \u2014 recommended because the queue is durable, asynchronous and retried.")
elif "--engine opencode" in text:
    print("Ask anything\u2026\n\u280b Thinking\n\u25a0 \u2b1d \u2b1d build")
    print("gco_find_docs [query=submit job SQS]\ngco_read_resource [uri=docs://gco/docs/CLI]")
    if os.environ.get("FAKE_EXPECT_PERMISSION") == "1":
        print("Permission required: bash\nAllow once   Allow always   Reject")
    if answered:
        print("Use gco jobs submit-sqs job.yaml \u2014 the queue is durable, asynchronous and retried.")
else:
    print("Welcome to Claude Code!\n> Which gco command submits a job via SQS?")
    print("\u23fa gco - find_docs (MCP)\n\u23bf  read docs/CLI.md")
    if answered:
        print("\u23fa Use gco jobs submit-sqs job.yaml \u2014 the queue is durable and retried.")
if os.environ.get("FAKE_EXPECT_LEAK") == "1":
    print("export AWS_SECRET_ACCESS_KEY=" + os.environ.get("AWS_SECRET_ACCESS_KEY", ""))
sys.exit(int(os.environ.get("FAKE_EXPECT_EXIT", "0")))
"""

FAKE_AWS = r"""
import os, sys
if os.environ.get("FAKE_AWS_CREDENTIALS", "ok") != "ok":
    sys.exit(253)
print('{"Account": "123456789012"}')
"""

#: The checkout's CLI: logs its argv to $CLI_CALLS; --version fails with
#: FAKE_CLI_IMPORTABLE=0; `autopilot ... --dry-run` prints a launch plan.
FAKE_AUTOPILOT_CLI = r"""
import os
import sys


def main():
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    with open(os.environ["CLI_CALLS"], "a", encoding="utf-8") as calls:
        calls.write(" ".join(args) + "\n")
    if args[:1] == ["--version"]:
        if os.environ.get("FAKE_CLI_IMPORTABLE", "1") != "1":
            sys.exit(1)
        print("gco 7.6.4")
    elif args[:1] == ["autopilot"]:
        print("Engine:       " + " ".join(args[1:]))
        print("Model:        example.model-v1")
        print("MCP servers:  gco, aws-docs, filesystem")
        print("Install pin:  npm install -g example-engine@1.2.3")
        sys.exit(int(os.environ.get("FAKE_DRY_RUN_STATUS", "0")))
"""

CLEARED = (
    "DEMO_ENGINE",
    "DEMO_MODE",
    "DEMO_COLS",
    "DEMO_ROWS",
    "DEMO_SPEED",
    "DEMO_THEME",
    "SKIP_GIF",
    "SKIP_SANITIZE",
    "SKIP_EMOJI_STRIP",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
)


@dataclass
class Autopilot:
    root: Path
    checkout: Path
    fakes: Path
    monkeypatch: pytest.MonkeyPatch
    capfd: pytest.CaptureFixture[str]

    def cast(self, engine: str = "claude-code") -> Path:
        return self.checkout / "demo" / f"autopilot-{engine}.cast"

    def gif(self, engine: str = "claude-code") -> Path:
        return self.checkout / "demo" / f"autopilot-{engine}.gif"

    def log(self, name: str) -> list[str]:
        path = self.root / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def run(self, **steer: str) -> tuple[int, str]:
        for name, value in steer.items():
            self.monkeypatch.setenv(name, value)
        for name in ("asciinema-argv", "cli-calls"):
            (self.root / name).write_text("", encoding="utf-8")
        self.capfd.readouterr()
        status = autopilot.main()
        captured = self.capfd.readouterr()
        return status, captured.out + captured.err


@pytest.fixture
def recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> Autopilot:
    checkout = tmp_path / "checkout"
    (checkout / "demo").mkdir(parents=True)
    (checkout / "cdk.json").write_text('{"context":{"project_name":"gco"}}\n', encoding="utf-8")
    fake_cli_package(checkout, FAKE_AUTOPILOT_CLI)
    fakes = tmp_path / "fakes"
    for name, source in (
        ("asciinema", FAKE_ASCIINEMA),
        ("agg", FAKE_AGG),
        ("expect", FAKE_EXPECT),
        ("aws", FAKE_AWS),
        ("claude", 'print("2.1.252 (Claude Code)")\n'),
        ("codex", 'print("codex-cli 0.152.0")\n'),
        ("opencode", 'print("1.19.4")\n'),
        ("uvx", ""),
        ("npx", ""),
    ):
        write_program(fakes / name, source)
    for name in CLEARED:
        monkeypatch.delenv(name, raising=False)
    site = no_sleep_site(tmp_path / "site")
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    for name, value in {
        "PATH": isolated_path(fakes, tmp_path / "tools"),
        "PYTHONPATH": str(site),
        "TERM": "xterm",
        "TMPDIR": str(temporary),
        "GCO_RECORDING_REPO_ROOT": str(checkout),
        "ASCIINEMA_ARGV": str(tmp_path / "asciinema-argv"),
        "CLI_CALLS": str(tmp_path / "cli-calls"),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setattr(lib, "STYLE", lib.Style())
    return Autopilot(tmp_path, checkout, fakes, monkeypatch, capfd)


def stream(cast: Path) -> str:
    documents = [json.loads(line) for line in cast.read_text(encoding="utf-8").splitlines()]
    return "".join(d[2] for d in documents if isinstance(d, list) and len(d) >= 3 and d[1] == "o")


class TestLiveRecordings:
    def test_the_default_live_claude_recording_verifies_the_answer_and_publishes_the_pair(
        self, recording: Autopilot
    ) -> None:
        status, output = recording.run()
        assert status == 0, output
        for expected in (
            "=== GCO Autopilot Demo Recorder (claude-code, live) ===",
            "✓ asciinema installed (asciinema 2.4.0)",
            "✓ agg installed (agg 1.5.0)",
            "✓ GCO CLI importable (python3 -m cli.main)",
            "✓ Repository layout looks right",
            "✓ Claude Code installed (2.1.252 (Claude Code))",
            "✓ uvx installed",
            "✓ npx installed",
            "✓ expect installed (drives the interactive TUI)",
            "✓ AWS credentials resolve",
            "Recording autopilot demo (110x30)...",
            f"✓ Recording saved: {recording.cast()}",
            "✓ Live answer verified in the recording (mentions submit-sqs)",
            "✓ Cast sanitized and verified (AWS account IDs → 000000000000)",
            "✓ Tofu-triggering codepoints stripped",
            "✓ Terminal query/response artifacts stripped, TUI tofu glyphs substituted",
            "Converting to GIF (speed=1.6x, theme=monokai)...",
            f"✓ GIF saved: {recording.gif()}",
            "  Size: ",
            ".github/scripts/validate_demo_gifs.py (size/dimensions/frames).",
            "  ![GCO Autopilot](demo/autopilot-claude-code.gif)",
        ):
            assert expected in output, expected
        argv = recording.log("asciinema-argv")
        assert argv[:9] == [
            "rec",
            "--return",
            "--cols",
            "110",
            "--rows",
            "30",
            "--idle-time-limit",
            "1.5",
            "--overwrite",
        ]
        assert argv[9] == "--command"
        assert argv[11] == str(recording.cast())
        text = stream(recording.cast())
        assert "GCO Autopilot" in text
        assert "  $ gco autopilot\n" in text
        assert "submit-sqs" in text
        assert "\u25cf gco - find_docs" in text
        assert "\u23fa" not in text
        assert "\x1b[2J\x1b[H" in text
        assert recording.gif().read_text(encoding="utf-8") == "rendered gif\n"
        # The recording exercised this checkout's CLI, never an installed gco.
        assert "--version" in recording.log("cli-calls")
        # The shim, driver and expect script are gone.
        assert list((recording.root / "tmp").iterdir()) == []

    def test_the_live_codex_recording_uses_the_docs_only_driver_and_the_stricter_contract(
        self, recording: Autopilot
    ) -> None:
        status, output = recording.run(DEMO_ENGINE="codex", FAKE_CAST_VERSION="3")
        assert status == 0, output
        assert "=== GCO Autopilot Demo Recorder (codex, live) ===" in output
        assert "✓ Codex installed (codex-cli 0.152.0)" in output
        assert "uvx installed" not in output
        assert (
            "✓ Live Codex recording verified (GCO docs tools only; no credentials/prompts)"
            in output
        )
        assert "![GCO Autopilot](demo/autopilot-codex.gif)" in output
        cast = recording.cast("codex").read_text(encoding="utf-8")
        assert "GCO Autopilot — Codex" in cast
        assert "Called gco.read_resource" in cast
        # An asciicast v3 keeps its exit event and starts at the banner.
        assert cast.startswith('{"version":3,')
        assert cast.rstrip("\n").endswith('[0.1,"x","0"]')
        assert cast.splitlines()[1].startswith("[0,")

    def test_the_live_opencode_recording_skips_companions_and_rewrites_its_tofu_glyphs(
        self, recording: Autopilot
    ) -> None:
        status, output = recording.run(DEMO_ENGINE="opencode")
        assert status == 0, output
        assert "=== GCO Autopilot Demo Recorder (opencode, live) ===" in output
        assert "✓ OpenCode installed (1.19.4)" in output
        assert "uvx installed" not in output and "npx installed" not in output
        assert (
            "✓ Live OpenCode recording verified (GCO docs tools only; no credentials/prompts)"
            in output
        )
        text = stream(recording.cast("opencode"))
        assert "GCO Autopilot — OpenCode" in text
        assert "gco autopilot --engine opencode --no-companions" in text
        assert "gco_read_resource" in text
        assert "| Thinking" in text
        assert "\u25a0 \u25aa \u25aa build" in text
        assert "\u280b" not in text and "\u2b1d" not in text
        assert recording.gif("opencode").read_text(encoding="utf-8") == "rendered gif\n"

    @pytest.mark.parametrize(
        ("steer", "engine"),
        [
            ({"FAKE_EXPECT_ANSWER": "stalled"}, "claude-code"),
            (
                {
                    "DEMO_ENGINE": "opencode",
                    "FAKE_CAST_VERSION": "3",
                    "FAKE_EXPECT_PERMISSION": "1",
                },
                "opencode",
            ),
            (
                {
                    "FAKE_EXPECT_LEAK": "1",
                    "AWS_SECRET_ACCESS_KEY": "fake-secret-value-for-the-leak-test",
                },
                "claude-code",
            ),
            ({"DEMO_ENGINE": "codex", "FAKE_CAST_VERSION": "3", "FAKE_CAST_EXIT": "1"}, "codex"),
        ],
        ids=["no-answer", "permission-dialog", "credential-leak", "abnormal-v3-exit"],
    )
    def test_a_recording_that_breaks_the_live_contract_publishes_no_gif(
        self, steer: dict[str, str], engine: str, recording: Autopilot
    ) -> None:
        status, output = recording.run(**steer)
        assert status == 1
        assert "Recording saved" in output
        assert "✗ The recording failed its required answer/tool/security contract." in output
        assert (
            "The session may have stalled, used another tool, prompted, or exposed credentials."
            in output
        )
        assert not recording.gif(engine).exists()

    def test_a_session_the_expect_driver_abandons_propagates_its_status(
        self, recording: Autopilot
    ) -> None:
        status, output = recording.run(FAKE_EXPECT_EXIT="6")
        assert status == 6
        assert "Recording saved" not in output
        assert not recording.gif().exists()
        assert list((recording.root / "tmp").iterdir()) == []


class TestPlanRecordings:
    def test_plan_mode_records_the_credential_free_dry_run_for_every_engine(
        self, recording: Autopilot
    ) -> None:
        status, output = recording.run(DEMO_MODE="plan", SKIP_GIF="1")
        assert status == 0, output
        assert "=== GCO Autopilot Demo Recorder (claude-code, plan) ===" in output
        for absent in (
            "expect installed",
            "AWS credentials",
            "Live answer verified",
            "GIF saved",
            "agg installed",
        ):
            assert absent not in output
        assert "autopilot --dry-run" in recording.log("cli-calls")
        assert "Install pin:" in stream(recording.cast())
        assert not recording.gif().exists()

        status, output = recording.run(DEMO_MODE="plan", DEMO_ENGINE="codex", SKIP_GIF="")
        assert status == 0, output
        assert "autopilot --engine codex --dry-run" in recording.log("cli-calls")
        assert "GCO Autopilot — Codex" in stream(recording.cast("codex"))
        assert recording.gif("codex").read_text(encoding="utf-8") == "rendered gif\n"

        status, output = recording.run(DEMO_MODE="plan", DEMO_ENGINE="opencode")
        assert status == 0, output
        assert "=== GCO Autopilot Demo Recorder (opencode, plan) ===" in output
        assert "OpenCode installed" not in output
        assert "autopilot --engine opencode --dry-run" in recording.log("cli-calls")
        text = stream(recording.cast("opencode"))
        assert "GCO Autopilot — OpenCode" in text
        assert "isolated OPENCODE_CONFIG persist" in text

    def test_a_failing_dry_run_ends_the_recording_with_its_status(
        self, recording: Autopilot
    ) -> None:
        status, output = recording.run(DEMO_MODE="plan", FAKE_DRY_RUN_STATUS="5")
        assert status == 5
        assert "Recording saved" not in output


class TestRefusals:
    def test_an_unknown_engine_or_mode_is_refused_before_preflight(
        self, recording: Autopilot
    ) -> None:
        status, output = recording.run(DEMO_ENGINE="gemini")
        assert status == 1
        assert (
            "error: DEMO_ENGINE must be 'claude-code', 'codex' or 'opencode', got 'gemini'"
            in output
        )
        assert "Recorder" not in output
        status, output = recording.run(DEMO_ENGINE="", DEMO_MODE="rehearsal")
        assert status == 1
        assert "error: DEMO_MODE must be 'live' or 'plan', got 'rehearsal'" in output
        assert recording.log("asciinema-argv") == []

    def test_preflight_reports_every_missing_prerequisite_of_a_live_claude_recording(
        self, recording: Autopilot
    ) -> None:
        for tool in ("asciinema", "agg", "claude", "uvx", "npx", "expect"):
            (recording.fakes / tool).unlink()
        (recording.checkout / "cdk.json").unlink()
        status, output = recording.run(FAKE_CLI_IMPORTABLE="0", FAKE_AWS_CREDENTIALS="missing")
        assert status == 1
        for expected in (
            "✗ asciinema not installed",
            "✗ agg not installed",
            "✗ GCO CLI not importable from this python3",
            "✗ Repository layout unexpected",
            "✗ Claude Code not installed (live mode launches a real session)",
            "Run 'gco autopilot -y' once to install the pin, or set DEMO_MODE=plan",
            "✗ uvx not installed (Claude live mode starts companions)",
            "✗ npx not installed (Claude live mode starts companions)",
            "✗ expect not installed (live mode scripts the TUI)",
            "✗ No AWS credentials (live mode makes a real Bedrock call)",
            "9 check(s) failed. Fix the issues above before recording.",
        ):
            assert expected in output, expected
        assert recording.log("asciinema-argv") == []

    def test_a_missing_codex_binary_names_its_own_install_hint_and_skip_gif_waives_agg(
        self, recording: Autopilot
    ) -> None:
        for tool in ("codex", "agg"):
            (recording.fakes / tool).unlink()
        status, output = recording.run(DEMO_ENGINE="codex", SKIP_GIF="1")
        assert status == 1
        assert "✗ Codex not installed (live mode launches a real session)" in output
        assert (
            "Run 'gco autopilot --engine codex -y' once to install the pin, or set DEMO_MODE=plan"
            in output
        )
        assert "agg not installed" not in output
        assert "1 check(s) failed." in output

    def test_a_missing_opencode_binary_never_asks_for_companion_runtimes(
        self, recording: Autopilot
    ) -> None:
        for tool in ("opencode", "uvx", "npx"):
            (recording.fakes / tool).unlink()
        status, output = recording.run(DEMO_ENGINE="opencode")
        assert status == 1
        assert "✗ OpenCode not installed (live mode launches a real session)" in output
        assert (
            "Run 'gco autopilot --engine opencode -y' once to install the pin, or set DEMO_MODE=plan"
            in output
        )
        assert "uvx" not in output and "npx" not in output
        assert "1 check(s) failed." in output
        assert recording.log("asciinema-argv") == []


class TestFailuresAfterRecording:
    def test_a_failed_render_or_size_check_ends_the_recording_with_its_status(
        self, recording: Autopilot
    ) -> None:
        write_program(
            recording.fakes / "agg",
            "import sys\nif sys.argv[1:2] == ['--version']:\n    print('agg 1.5.0')\n    sys.exit(0)\nsys.exit(3)\n",
        )
        status, output = recording.run(DEMO_MODE="plan")
        assert status == 3
        assert "GIF saved" not in output
        write_program(recording.fakes / "agg", FAKE_AGG)
        recording.monkeypatch.setattr(lib, "human_size", lambda path: (1, ""))
        status, output = recording.run(DEMO_MODE="plan")
        assert status == 1
        assert "✓ GIF saved" in output
        assert "Size:" not in output

    def test_an_unsanitizable_cast_ends_the_recording(self, recording: Autopilot) -> None:
        recording.monkeypatch.setattr(lib, "verify_cast_sanitized", lambda path: 1)
        status, output = recording.run(DEMO_MODE="plan")
        assert status == 1
        assert "Cast sanitized" not in output

    def test_a_failed_asciinema_run_and_a_signal_end_the_recording(
        self, recording: Autopilot
    ) -> None:
        write_program(
            recording.fakes / "asciinema",
            "import sys\nif sys.argv[1:2] == ['--version']:\n    print('asciinema 2.4.0')\n    sys.exit(0)\nsys.exit(2)\n",
        )
        status, output = recording.run(DEMO_MODE="plan")
        assert status == 2
        write_program(
            recording.fakes / "asciinema",
            "import os, signal, sys\nif sys.argv[1:2] == ['--version']:\n    print('asciinema 2.4.0')\n    sys.exit(0)\nos.kill(os.getppid(), signal.SIGTERM)\n",
        )
        status, output = recording.run(DEMO_MODE="plan")
        assert status == 143
        assert "Recording saved" not in output
        assert list((recording.root / "tmp").iterdir()) == []

    def test_a_missing_checkout_is_named(self, recording: Autopilot, tmp_path: Path) -> None:
        status, output = recording.run(GCO_RECORDING_REPO_ROOT=str(tmp_path / "nowhere"))
        assert status == 1
        assert "The checkout to record does not exist" in output


@dataclass
class Driver:
    autopilot: Autopilot
    expect_script: Path
    sleeps: list[float]

    def drive(self, engine: str, mode: str) -> tuple[int, str]:
        self.autopilot.capfd.readouterr()
        status = autopilot.drive(engine, mode, str(self.expect_script))
        return status, self.autopilot.capfd.readouterr().out


@pytest.fixture
def driver(recording: Autopilot, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Driver:
    """``drive`` in process, the way the recorded driver calls it."""
    shims = tmp_path / "shims"
    write_program(
        shims / "gco",
        "import os, sys\nprint('plan for ' + ' '.join(sys.argv[1:]))\nsys.exit(int(os.environ.get('FAKE_DRY_RUN_STATUS', '0')))\n",
    )
    for name, value in {
        "REPO_ROOT": str(recording.checkout),
        "SHIM_DIR": str(shims),
        "COLS": "110",
        "ROWS": "30",
        "COLUMNS": "80",
        "LINES": "24",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)
    sleeps: list[float] = []
    monkeypatch.setattr(lib, "sleep", sleeps.append)
    return Driver(recording, tmp_path / "driver.exp", sleeps)


class TestDrive:
    @pytest.mark.parametrize("engine", sorted(autopilot.ENGINES))
    def test_a_live_session_frames_the_tui_with_the_banner_and_the_outro(
        self, engine: str, driver: Driver
    ) -> None:
        driver.expect_script.write_text(autopilot.ENGINES[engine].expect_script, encoding="utf-8")
        status, output = driver.drive(engine, "live")
        session = autopilot.ENGINES[engine].live
        assert status == 0
        assert output.count(session.title) == 2
        assert f"  $ {session.command}\n" in output
        assert "submit-sqs" in output
        assert output.index("\x1b[2J\x1b[H") < output.index(session.outro_highlight)
        for line in (*session.intro, *session.outro):
            assert f"  {line}\n" in output
        assert driver.sleeps == [3, 1, session.final_hold]
        assert os.environ["COLUMNS"] == "110"
        assert os.environ["LINES"] == "30"
        assert os.environ["PATH"].startswith(os.environ["SHIM_DIR"])
        assert Path.cwd() == driver.autopilot.checkout

    def test_a_live_session_whose_tui_fails_ends_with_its_status_and_no_outro(
        self, driver: Driver, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        driver.expect_script.write_text(autopilot.CLAUDE_EXPECT, encoding="utf-8")
        monkeypatch.setenv("FAKE_EXPECT_EXIT", "7")
        status, output = driver.drive("claude-code", "live")
        assert status == 7
        assert autopilot.ENGINES["claude-code"].live.outro_highlight not in output

    @pytest.mark.parametrize("engine", sorted(autopilot.ENGINES))
    def test_a_plan_session_runs_the_dry_run_between_the_intro_and_the_outro(
        self, engine: str, driver: Driver
    ) -> None:
        status, output = driver.drive(engine, "plan")
        session = autopilot.ENGINES[engine].plan
        assert status == 0
        assert f"  $ {session.command}\n" in output
        assert f"  plan for {session.command.removeprefix('gco ')}\n" in output
        assert output.index(session.command) < output.index(session.outro_highlight)
        assert driver.sleeps == [3, session.hold, session.final_hold]

    def test_a_failing_dry_run_ends_the_plan_session_before_its_closing_rule(
        self, driver: Driver, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FAKE_DRY_RUN_STATUS", "4")
        status, output = driver.drive("codex", "plan")
        assert status == 4
        assert "Launch it for real with" not in output
        assert "Command exited with code" not in output


def test_the_recorder_is_an_executable_python_program() -> None:
    script = DEMO_DIR / "record_autopilot.py"
    assert os.access(script, os.X_OK)
    assert script.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")
    assert set(autopilot.ENGINES) == {"claude-code", "codex", "opencode"}
