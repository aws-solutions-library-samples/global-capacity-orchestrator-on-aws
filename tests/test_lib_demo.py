"""`demo/lib_demo.py`, the helpers every demo script shares: output, waits, feature detection, the recording guards and lock, the cast passes, `render_gif` and paired publication.

The functions are called in process with every external tool (git aside, which
runs for real on throwaway repositories) faked by a Python program on an
isolated PATH, and with file operations made to fail through monkeypatched
``os``/``shutil`` calls. Covered: colours from tput and their absence, the
banner, header and narration lines, ``run_cmd`` (status, indentation, a missing
final newline, ``exit_on_failure``), the inference waits and fail-closed
reports, the pause and countdown, ``wait_for_job``; feature detection from
cdk.json with GCO_DEMO_ENABLE's whole-name, one-way overrides and the override
validation; the ARN helpers; the Git, account and kube-context guards and every
way each fails closed; the recorder lock, including handled signals around its
atomic acquisition; the sanitizer, verifier and emoji pass; ``render_gif``;
the cast/GIF publication with every refusal, backup and rollback failure; and
the preflight, signal and cleanup machinery of the recorders. The sanitizer's
byte-for-byte parity with the Bash implementation it replaced is pinned
separately in tests/test_demo_cast_passes.py.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests._demo_scripts import DEMO_DIR, REPO_ROOT, isolated_path, load_demo_script, write_program

lib = load_demo_script("lib_demo")
#: The real ``sleep``, before the autouse fixture replaces it.
REAL_SLEEP = lib.sleep
#: The real ``os.replace``, for a test that makes renames work again.
REAL_REPLACE = os.replace

FAKE_KEY_ID = "AKIAIOSFODNN7EXAMPLE"  # AWS's documented example access-key ID

#: The variables the helpers read; each test starts without them.
DEMO_VARIABLES = (
    "GCO_EXPECTED_GIT_SHA",
    "GCO_EXPECTED_ACCOUNT_ID",
    "GCO_RECORDING_LIVE",
    "GCO_DEMO_ENABLE",
    "GCO_DEMO_GUARDED_RECORDING",
    "GCO_DEMO_NONINTERACTIVE",
    "GCO_DEMO_FAST",
    "GCO_DEMO_REGION",
    "SKIP_SANITIZE",
    "SKIP_EMOJI_STRIP",
    "DEMO_FONT_FAMILY",
    "COLUMNS",
)


@pytest.fixture(autouse=True)
def clean_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """No demo variables, a PATH without real gco/kubectl/aws, and no real sleeping."""
    for name in DEMO_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", isolated_path(tmp_path / "fakes", tmp_path / "tools"))
    monkeypatch.setenv("TERM", "dumb")
    sleeps: list[float] = []
    monkeypatch.setattr(lib, "sleep", sleeps.append)
    monkeypatch.setattr(lib, "STYLE", lib.Style())
    return sleeps


@pytest.fixture
def sleeps(clean_environment: list[float]) -> list[float]:
    return clean_environment


@pytest.fixture
def fakes(tmp_path: Path) -> Path:
    """The directory first on PATH, where a test writes its fake tools."""
    return tmp_path / "fakes"


def fake(fakes: Path, name: str, source: str) -> Path:
    return write_program(fakes / name, source)


#: A fake that logs its argv (one line per call) to $CALLS and prints $REPLY.
LOGGING_FAKE = """
import os, sys
with open(os.environ["CALLS"], "a", encoding="utf-8") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\\n")
sys.stdout.write(os.environ.get("REPLY", ""))
sys.exit(int(os.environ.get("STATUS", "0")))
"""


def logging_fake(fakes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    calls = tmp_path / f"{name}.calls"
    calls.touch()
    monkeypatch.setenv("CALLS", str(calls))
    fake(fakes, name, LOGGING_FAKE)
    return calls


def git(repo: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *arguments], check=True, capture_output=True, text=True
    )
    return completed.stdout.strip()


def init_repo(repo: Path, files: dict[str, str]) -> str:
    """A repository with ``files`` committed; its HEAD SHA."""
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q")
    git(repo, "add", "-A", ".")
    git(
        repo,
        "-c",
        "user.name=CI",
        "-c",
        "user.email=ci@example.invalid",
        "commit",
        "-q",
        "-m",
        "fixture",
    )
    return git(repo, "rev-parse", "HEAD")


def output_of(capfd: pytest.CaptureFixture[str]) -> str:
    captured = capfd.readouterr()
    return captured.out + captured.err


def write_cast(path: Path, *events: object, header: object | None = None) -> Path:
    lines = [json.dumps(header)] if header is not None else []
    lines.extend(json.dumps(event) for event in events)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def rendered(path: Path) -> str:
    """The concatenated output stream of a cast."""
    documents = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return "".join(
        document[2]
        for document in documents
        if isinstance(document, list) and len(document) >= 3 and document[1] == "o"
    )


HEADER = {"version": 2, "width": 80, "height": 24}


# ── Output and running commands ──────────────────────────────────────────────


class TestRunningCommands:
    def test_run_reports_a_missing_program_as_127_and_an_unrunnable_one_as_126(
        self, tmp_path: Path
    ) -> None:
        assert lib.run(["gco-never-installed"]) == 127
        not_executable = tmp_path / "plain"
        not_executable.write_text("", encoding="utf-8")
        assert lib.run([str(not_executable)]) == 126
        assert lib.capture(["gco-never-installed"]) == (127, "")
        assert lib.capture([str(not_executable)]) == (126, "")

    def test_a_signal_is_reported_as_128_plus_its_number(self, fakes: Path) -> None:
        fake(fakes, "killed", "import os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n")
        assert lib.run(["killed"]) == 143
        assert lib.exit_status(-9) == 137
        assert lib.exit_status(3) == 3

    def test_capture_keeps_or_strips_trailing_newlines_like_command_substitution(
        self, fakes: Path
    ) -> None:
        fake(
            fakes,
            "lines",
            "import sys\nsys.stdout.write('a\\nb\\n\\n')\nsys.stderr.write('e\\n')\n",
        )
        assert lib.capture(["lines"]) == (0, "a\nb")
        assert lib.capture(["lines"], strip=False) == (0, "a\nb\n\n")
        assert "e" in lib.capture(["lines"], stderr=subprocess.STDOUT)[1].split("\n")

    def test_output_lines_and_first_line_read_text_the_way_grep_and_head_do(self) -> None:
        assert lib.output_lines("") == []
        assert lib.output_lines("a\n") == ["a"]
        assert lib.output_lines("a\n\nb") == ["a", "", "b"]
        assert lib.first_line("one\ntwo") == "one"
        assert lib.first_line("") == ""

    def test_prefix_lines_indents_like_sed_and_keeps_a_missing_final_newline(self) -> None:
        assert lib.prefix_lines(b"", b"  ") == b""
        assert lib.prefix_lines(b"a\nb\n", b"  ") == b"  a\n  b\n"
        assert lib.prefix_lines(b"a\nb", b"  ") == b"  a\n  b"
        assert lib.prefix_lines(b"\n", b"  ") == b"  \n"

    def test_run_required_ends_the_script_with_the_status_and_names_a_missing_tool(
        self, fakes: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fake(fakes, "ok", "")
        fake(fakes, "broken", "import sys\nsys.exit(5)\n")
        lib.run_required(["ok"])
        with pytest.raises(lib.DemoExit) as stopped:
            lib.run_required(["broken"])
        assert stopped.value.code == 5
        with pytest.raises(lib.DemoExit) as missing:
            lib.run_required(["clear-never-installed"])
        assert missing.value.code == 127
        assert "clear-never-installed: command not found" in output_of(capfd)

    def test_read_line_trims_like_read_r_and_reports_end_of_input(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import io

        monkeypatch.setattr(sys, "stdin", io.StringIO("  force \t\npartial"))
        assert lib.read_line() == ("force", True)
        assert lib.read_line() == ("partial", False)
        assert lib.read_line() == ("", False)

    def test_sleep_waits_through_time_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        slept: list[float] = []
        monkeypatch.setattr(lib.time, "sleep", slept.append)
        REAL_SLEEP(2)
        assert slept == [2]


#: A tput that answers each capability with a marker and `cols` with $TPUT_COLS.
FAKE_TPUT = """
import os, sys
args = sys.argv[1:]
if args == ["cols"]:
    value = os.environ.get("TPUT_COLS", "80")
    if value == "fail":
        sys.exit(1)
    print(value)
else:
    sys.stdout.write("<" + "-".join(args) + ">")
"""


class TestColours:
    def test_no_colour_without_a_terminal_tput_or_a_real_terminal_type(
        self, fakes: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake(fakes, "tput", FAKE_TPUT)
        monkeypatch.setattr(lib.os, "isatty", lambda fd: True)
        for term in ("dumb", ""):
            monkeypatch.setenv("TERM", term)
            lib.setup_colors()
            assert not any(vars(lib.STYLE).values())
        monkeypatch.delenv("TERM")
        lib.setup_colors()
        assert not any(vars(lib.STYLE).values())
        monkeypatch.setenv("TERM", "xterm")
        monkeypatch.setattr(lib.os, "isatty", lambda fd: False)
        lib.setup_colors()
        assert not any(vars(lib.STYLE).values())

    def test_a_colour_terminal_takes_every_attribute_from_tput(
        self, fakes: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake(fakes, "tput", FAKE_TPUT)
        monkeypatch.setenv("TERM", "xterm")
        monkeypatch.setattr(lib.os, "isatty", lambda fd: fd == 1)
        lib.setup_colors()
        assert lib.STYLE.bold == "<bold>"
        assert lib.STYLE.reset == "<sgr0>"
        assert lib.STYLE.green == "<setaf-2>"
        assert lib.STYLE.bg_blue == "<setab-4>"

    def test_setup_colors_clears_colours_a_previous_call_set(
        self, fakes: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake(fakes, "tput", FAKE_TPUT)
        monkeypatch.setenv("TERM", "xterm")
        monkeypatch.setattr(lib.os, "isatty", lambda fd: True)
        lib.setup_colors()
        monkeypatch.setenv("TERM", "dumb")
        lib.setup_colors()
        assert not any(vars(lib.STYLE).values())

    def test_pauses_are_shorter_with_any_gco_demo_fast_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert lib.setup_pauses() == lib.Pauses(short=3, long=5)
        for value in ("1", "0", "yes"):
            monkeypatch.setenv("GCO_DEMO_FAST", value)
            assert lib.setup_pauses() == lib.Pauses(short=1, long=2)
        monkeypatch.setenv("GCO_DEMO_FAST", "")
        assert lib.setup_pauses() == lib.Pauses(short=3, long=5)


class TestDisplay:
    def test_narration_lines(self, capfd: pytest.CaptureFixture[str]) -> None:
        lib.narrate("hello world")
        lib.highlight("test item")
        lib.success("it worked")
        lib.warn("something broke")
        lib.spacer()
        assert capfd.readouterr().out == (
            "  hello world\n  ▸ test item\n  ✓ it worked\n  ⚠ something broke\n\n"
        )

    def test_feature_status(self) -> None:
        assert lib.feature_status(True) == "enabled"
        assert lib.feature_status(False) == "disabled"
        lib.STYLE.green, lib.STYLE.dim, lib.STYLE.reset = "<g>", "<d>", "<r>"
        assert lib.feature_status(True) == "<g>enabled<r>"
        assert lib.feature_status(False) == "<d>disabled<r>"

    def test_tput_columns_falls_back_when_tput_is_missing_fails_or_prints_no_number(
        self, fakes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PATH", isolated_path(fakes, tmp_path / "no-tput", hide=("tput",)))
        assert lib.tput_columns(72) == 72
        fake(fakes, "tput", FAKE_TPUT)
        monkeypatch.setenv("TPUT_COLS", "131")
        assert lib.tput_columns(72) == 131
        monkeypatch.setenv("TPUT_COLS", "fail")
        assert lib.tput_columns(72) == 72
        monkeypatch.setenv("TPUT_COLS", "wide")
        assert lib.tput_columns(80) == 80

    def test_banner_centres_the_title_in_the_capped_terminal_width(
        self, fakes: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fake(fakes, "tput", FAKE_TPUT)
        monkeypatch.setenv("TPUT_COLS", "20")
        lib.banner("Test Title")
        assert capfd.readouterr().out == f"\n{' ' * 20}\n     Test Title     \n{' ' * 20}\n\n"
        monkeypatch.setenv("TPUT_COLS", "300")
        lib.banner("odd")
        lines = capfd.readouterr().out.split("\n")
        assert lines[1] == " " * 120
        assert lines[2] == " " * 58 + "odd" + " " * 59

    def test_a_title_wider_than_the_terminal_pads_as_the_shell_printf_did(
        self, fakes: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        # printf '%*s' with a negative width pads to its absolute value, and
        # shell arithmetic rounds the half toward zero: (5 - 12) / 2 is -3.
        fake(fakes, "tput", FAKE_TPUT)
        monkeypatch.setenv("TPUT_COLS", "5")
        lib.banner("twelve chars")
        title = capfd.readouterr().out.split("\n")[2]
        assert title == "   twelve chars    "

    def test_banner_and_divider_default_to_72_columns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv(
            "PATH", isolated_path(tmp_path / "fakes", tmp_path / "no-tput", hide=("tput",))
        )
        lib.section_header(3, "MY SECTION")
        lines = capfd.readouterr().out.split("\n")
        assert lines[1] == "━" * 72
        assert lines[2] == "  [3]  MY SECTION"

    def test_section_header_uses_the_given_colour_or_cyan(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        lib.STYLE.cyan, lib.STYLE.bold, lib.STYLE.reset = "<c>", "<b>", "<r>"
        lib.section_header("1", "DEFAULT")
        lib.section_header("2", "BLUE", "<blue>")
        text = capfd.readouterr().out
        assert "<c><b>  [1]  DEFAULT<r>" in text
        assert "<blue><b>  [2]  BLUE<r>" in text

    def test_run_cmd_shows_the_command_and_indents_its_merged_output(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status = lib.run_cmd("echo out; echo err >&2; printf 'last'")
        assert status == 0
        rule = "─" * 60
        assert capfd.readouterr().out == (
            f"\n  $ echo out; echo err >&2; printf 'last'\n  {rule}\n  out\n  err\n  last  {rule}\n"
        )

    def test_run_cmd_propagates_the_status_and_warns(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert lib.run_cmd("bash -c 'exit 42'") == 42
        assert "⚠ Command exited with code 42" in capfd.readouterr().out

    def test_run_cmd_can_end_the_script_before_its_closing_rule(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(lib.DemoExit) as stopped:
            lib.run_cmd("echo partial; exit 3", exit_on_failure=True)
        assert stopped.value.code == 3
        text = capfd.readouterr().out
        assert text.endswith("  partial\n")
        assert "Command exited" not in text
        assert lib.run_cmd("true", exit_on_failure=True) == 0

    def test_countdown_ticks_once_a_second_and_pads_the_closing_line_by_bytes(
        self, sleeps: list[float], capfd: pytest.CaptureFixture[str]
    ) -> None:
        lib.countdown("Provisioning", 3)
        text = capfd.readouterr().out
        assert text.startswith("\r  Provisioning 3...\r  Provisioning 2...\r  Provisioning 1...")
        assert text.endswith("\r  " + "Provisioning done.".ljust(60) + "\n")
        assert sleeps == [1, 1, 1]
        lib.countdown("é", 0)
        assert capfd.readouterr().out == "\r  é done." + " " * 52 + "\n"


#: A gco that logs each call and succeeds from the $SUCCEED_FROM-th call on.
COUNTING_GCO = """
import os, sys
with open(os.environ["CALLS"], "a", encoding="utf-8") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\\n")
count = len(open(os.environ["CALLS"], encoding="utf-8").read().splitlines())
sys.exit(0 if count >= int(os.environ.get("SUCCEED_FROM", "1")) else 1)
"""

#: A kubectl for wait_for_job: `get job/...` fails until $GET_SUCCEEDS_FROM
#: calls, `wait` exits $WAIT_STATUS, `get pods` prints two lines.
WAITING_KUBECTL = """
import os, sys
args = sys.argv[1:]
with open(os.environ["CALLS"], "a", encoding="utf-8") as calls:
    calls.write(" ".join(args) + "\\n")
logged = open(os.environ["CALLS"], encoding="utf-8").read().splitlines()
if args[:1] == ["get"] and args[1].startswith("job/"):
    gets = sum(line.startswith("get job/") for line in logged)
    sys.exit(0 if gets >= int(os.environ.get("GET_SUCCEEDS_FROM", "1")) else 1)
if args[:1] == ["wait"]:
    sys.exit(int(os.environ.get("WAIT_STATUS", "0")))
if args[:2] == ["get", "pods"]:
    print("pod-a 0/1 Pending\\npod-b 0/1 Pending")
"""


class TestWaitsAndReports:
    def test_inference_generation_wait_retries_the_exact_global_completion_contract(
        self,
        fakes: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        sleeps: list[float],
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        calls = tmp_path / "gco.calls"
        calls.touch()
        monkeypatch.setenv("CALLS", str(calls))
        monkeypatch.setenv("SUCCEED_FROM", "2")
        fake(fakes, "gco", COUNTING_GCO)
        assert lib.wait_for_inference_generation("demo-llm", 4, 0) == 0
        invocations = calls.read_text(encoding="utf-8").splitlines()
        assert invocations == ["inference invoke demo-llm -p Reply with ready. --max-tokens 1"] * 2
        assert sleeps == [0]
        assert "retrying in 0s..." in capfd.readouterr().out

    def test_inference_generation_wait_fails_at_its_bounded_attempt_limit(
        self, fakes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
    ) -> None:
        calls = tmp_path / "gco.calls"
        calls.touch()
        monkeypatch.setenv("CALLS", str(calls))
        monkeypatch.setenv("SUCCEED_FROM", "99")
        fake(fakes, "gco", COUNTING_GCO)
        assert lib.wait_for_inference_generation("demo-llm", 3, 7) == 1
        assert len(calls.read_text(encoding="utf-8").splitlines()) == 3
        assert sleeps == [7, 7]
        assert lib.wait_for_inference_generation("demo-llm", 0, 7) == 1

    def test_cleanup_inference_endpoint_is_silent_when_the_delete_succeeds(
        self,
        fakes: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        calls = logging_fake(fakes, tmp_path, monkeypatch, "gco")
        assert lib.cleanup_inference_endpoint("demo-llm") == 0
        assert calls.read_text(encoding="utf-8") == "inference delete demo-llm -y\n"
        assert output_of(capfd) == ""

    def test_cleanup_inference_endpoint_names_the_endpoint_that_may_still_be_running(
        self, fakes: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fake(fakes, "gco", "import sys\nsys.exit(1)\n")
        assert lib.cleanup_inference_endpoint("demo-llm") == 1
        assert capfd.readouterr().err == (
            "WARNING: inference endpoint 'demo-llm' may still be running.\n"
            "Run: gco inference delete demo-llm -y\n"
        )

    def test_inference_lifecycle_report_suppresses_success_on_either_failure(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert lib.report_inference_lifecycle_result(1, 1) == 0
        assert "Endpoint deployed, invoked, and torn down — full lifecycle." in output_of(capfd)
        assert lib.report_inference_lifecycle_result(0, 1) == 1
        text = output_of(capfd)
        assert "refusing to publish a false-success recording" in text
        assert "torn down" not in text
        assert lib.report_inference_lifecycle_result(1, 0) == 1
        text = output_of(capfd)
        assert "refusing to publish an incomplete lifecycle recording" in text
        assert "torn down" not in text

    def test_report_feature_result_prints_the_claim_only_for_a_submitted_workload(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert lib.report_feature_result(1, "FSx for Lustre", "FSx throughput demonstrated") == 0
        assert "✓ FSx throughput demonstrated" in output_of(capfd)

    def test_report_feature_result_degrades_to_a_warning_in_a_live_presentation(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert lib.report_feature_result(0, "FSx for Lustre", "FSx throughput demonstrated") == 0
        text = output_of(capfd)
        assert "FSx for Lustre did not run: its workload could not be submitted." in text
        assert "deploy-all --enable" in text
        assert "FSx throughput demonstrated" not in text

    def test_report_feature_result_fails_a_guarded_recording(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("GCO_DEMO_GUARDED_RECORDING", "1")
        assert lib.report_feature_result(0, "Valkey", "Valkey caching demonstrated") == 1
        assert "Refusing to publish a recording that claims an unproven feature." in output_of(
            capfd
        )

    def test_pause_for_audience_waits_for_enter_when_interactive(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        import io

        monkeypatch.setattr(sys, "stdin", io.StringIO("\n"))
        assert lib.pause_for_audience() == 0
        assert "Press Enter to continue..." in capfd.readouterr().out
        assert lib.pause_for_audience() == 1

    def test_pause_for_audience_only_sleeps_in_non_interactive_mode(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sleeps: list[float],
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("GCO_DEMO_NONINTERACTIVE", "1")
        assert lib.pause_for_audience() == 0
        assert sleeps == [1]
        assert capfd.readouterr().out == ""

    def test_wait_for_job_spins_until_the_job_registers_then_waits_on_it(
        self,
        fakes: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        calls = tmp_path / "kubectl.calls"
        calls.touch()
        monkeypatch.setenv("CALLS", str(calls))
        monkeypatch.setenv("GET_SUCCEEDS_FROM", "2")
        fake(fakes, "kubectl", WAITING_KUBECTL)
        assert lib.wait_for_job("demo", "gco-jobs", 30) == 0
        text = capfd.readouterr().out
        assert "Waiting for job/demo to register..." in text
        assert "job/demo completed in" in text
        logged = calls.read_text(encoding="utf-8").splitlines()
        assert logged[:2] == ["get job/demo -n gco-jobs"] * 2
        assert logged[2].startswith("wait --for=condition=complete job/demo -n gco-jobs --timeout=")

    def test_wait_for_job_always_returns_0_and_lists_the_pods_on_a_timeout(
        self,
        fakes: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        calls = tmp_path / "kubectl.calls"
        calls.touch()
        monkeypatch.setenv("CALLS", str(calls))
        monkeypatch.setenv("WAIT_STATUS", "1")
        fake(fakes, "kubectl", WAITING_KUBECTL)
        assert lib.wait_for_job("fake-job", "fake-ns", 1) == 0
        text = capfd.readouterr().out
        # A budget under five seconds still gives kubectl wait five.
        assert "--timeout=5s" in calls.read_text(encoding="utf-8")
        assert "! job/fake-job still running after 1s — showing latest pod status" in text
        assert text.endswith("    pod-a 0/1 Pending\n    pod-b 0/1 Pending\n")

    def test_wait_for_job_with_no_budget_left_still_waits_five_seconds(
        self, fakes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = tmp_path / "kubectl.calls"
        calls.touch()
        monkeypatch.setenv("CALLS", str(calls))
        fake(fakes, "kubectl", WAITING_KUBECTL)
        assert lib.wait_for_job("late", "gco-jobs", 0) == 0
        assert calls.read_text(encoding="utf-8").splitlines() == [
            "wait --for=condition=complete job/late -n gco-jobs --timeout=5s"
        ]


def cdk(tmp_path: Path, context: dict[str, object]) -> Path:
    path = tmp_path / "cdk.json"
    path.write_text(json.dumps({"context": context}), encoding="utf-8")
    return path


ALL_OFF = {
    "helm": {name: {"enabled": False} for name in ("volcano", "kueue", "yunikorn", "slurm")},
    "fsx_lustre": {"enabled": False},
    "valkey": {"enabled": False},
    "aurora_pgvector": {"enabled": False},
    "vector_store": {"enabled": False},
}


class TestFeatureDetection:
    def test_demo_feature_forced_matches_whole_names_and_ignores_whitespace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert not lib.demo_feature_forced("valkey")
        monkeypatch.setenv("GCO_DEMO_ENABLE", "")
        assert not lib.demo_feature_forced("valkey")
        monkeypatch.setenv("GCO_DEMO_ENABLE", "fsx_lustre,valkey")
        assert lib.demo_feature_forced("fsx_lustre")
        assert lib.demo_feature_forced("valkey")
        assert not lib.demo_feature_forced("slurm")
        monkeypatch.setenv("GCO_DEMO_ENABLE", " fsx_lustre , valkey ,\n\t")
        assert lib.demo_feature_forced("fsx_lustre")
        assert lib.demo_feature_forced("valkey")
        # A prefix or suffix match would silently demo the wrong feature.
        monkeypatch.setenv("GCO_DEMO_ENABLE", "valkey_extra,xfsx_lustre")
        assert not lib.demo_feature_forced("valkey")
        assert not lib.demo_feature_forced("fsx_lustre")

    def test_detect_features_leaves_committed_defaults_alone_without_an_override(
        self, tmp_path: Path
    ) -> None:
        context = json.loads(json.dumps(ALL_OFF))
        context["helm"]["volcano"]["enabled"] = True
        context["helm"]["kueue"]["enabled"] = True
        features = lib.detect_features(cdk(tmp_path, context))
        assert features == lib.Features(
            volcano=True,
            kueue=True,
            yunikorn=False,
            slurm=False,
            fsx_lustre=False,
            valkey=False,
            aurora_pgvector=False,
            vector_store=False,
        )

    def test_detect_features_honors_gco_demo_enable_for_all_six_optional_features(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(
            "GCO_DEMO_ENABLE", "fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn"
        )
        features = lib.detect_features(cdk(tmp_path, ALL_OFF))
        assert (features.volcano, features.kueue) == (False, False)
        assert all(
            (
                features.yunikorn,
                features.slurm,
                features.fsx_lustre,
                features.valkey,
                features.aurora_pgvector,
                features.vector_store,
            )
        )

    def test_detect_features_reads_the_vector_store_flag_and_forces_it_one_way(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = cdk(tmp_path, {"vector_store": {"enabled": False}})
        assert lib.detect_features(path).vector_store is False
        monkeypatch.setenv("GCO_DEMO_ENABLE", "vector_store_extra")
        assert lib.detect_features(path).vector_store is False
        monkeypatch.setenv("GCO_DEMO_ENABLE", "vector_store")
        assert lib.detect_features(path).vector_store is True

    def test_detect_features_overrides_are_selective_and_never_disable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GCO_DEMO_ENABLE", "valkey")
        selective = lib.detect_features(cdk(tmp_path, ALL_OFF))
        assert (selective.valkey, selective.fsx_lustre, selective.aurora_pgvector) == (
            True,
            False,
            False,
        )
        monkeypatch.setenv("GCO_DEMO_ENABLE", "fsx_lustre")
        on = cdk(tmp_path, {"helm": {"volcano": {"enabled": True}}, "valkey": {"enabled": True}})
        kept = lib.detect_features(on)
        assert (kept.valkey, kept.volcano, kept.fsx_lustre) == (True, True, True)

    def test_values_follow_jq_alternative_semantics(self, tmp_path: Path) -> None:
        path = cdk(
            tmp_path,
            {
                "helm": {
                    "volcano": {"enabled": "true"},
                    "kueue": {"enabled": None},
                    "slurm": "oops",
                },
                "valkey": {"enabled": 1},
                "deployment_regions": {"regional": []},
                "eks_cluster": {"endpoint_access": False},
                "project_name": {"nested": [1, 2]},
            },
        )
        features = lib.detect_features(path)
        assert (features.volcano, features.kueue, features.slurm, features.valkey) == (
            True,
            False,
            False,
            False,
        )
        assert lib.detect_region(path) == "us-east-1"
        assert lib.detect_endpoint_access(path) == "PRIVATE"
        assert lib.project_name(path) == '{\n  "nested": [\n    1,\n    2\n  ]\n}'
        assert lib.jq_text(1.5, "x") == "1.5"
        assert lib.lookup([10, 20], (-1,)) == 20
        assert lib.lookup([10, 20], (2,)) is None
        assert lib.lookup({"a": 1}, (0,)) is None

    def test_detect_region_reads_cdk_json_and_respects_the_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = cdk(tmp_path, {"deployment_regions": {"regional": ["eu-west-1", "us-east-1"]}})
        assert lib.detect_region(path) == "eu-west-1"
        monkeypatch.setenv("GCO_DEMO_REGION", "ap-southeast-1")
        # The override wins without reading the file at all.
        assert lib.detect_region(tmp_path / "missing.json") == "ap-southeast-1"

    def test_the_repository_cdk_json_detects_cleanly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        path = REPO_ROOT / "cdk.json"
        features = lib.detect_features(path)
        assert all(isinstance(value, bool) for value in vars(features).values())
        assert lib.detect_endpoint_access(path) in ("PRIVATE", "PUBLIC", "PUBLIC_AND_PRIVATE")
        region = lib.detect_region(path)
        assert region.count("-") == 2
        assert lib.project_name(path)

    def test_verify_enablement_overrides_accepts_the_documented_six_feature_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(
            "GCO_DEMO_ENABLE", "fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn"
        )
        assert lib.verify_enablement_overrides(REPO_ROOT) == 0

    def test_verify_enablement_overrides_is_a_no_op_when_unset_or_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(lib.sys, "executable", "")
        assert lib.verify_enablement_overrides(REPO_ROOT) == 0
        monkeypatch.setenv("GCO_DEMO_ENABLE", "")
        assert lib.verify_enablement_overrides(REPO_ROOT) == 0

    def test_verify_enablement_overrides_rejects_a_typo_with_a_single_line_error(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("GCO_DEMO_ENABLE", "fsx_lustre,slurmm")
        assert lib.verify_enablement_overrides(REPO_ROOT) == 1
        text = output_of(capfd)
        assert "slurmm" in text
        assert "yunikorn" in text
        assert "Traceback" not in text

    def test_verify_enablement_overrides_tells_a_missing_interpreter_from_an_invalid_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("GCO_DEMO_ENABLE", "valkey")
        interpreter = sys.executable
        monkeypatch.setattr(lib.sys, "executable", "")
        assert lib.verify_enablement_overrides(REPO_ROOT) == 2
        assert "python3 is required to validate GCO_DEMO_ENABLE." in output_of(capfd)
        monkeypatch.setattr(lib.sys, "executable", interpreter)
        assert lib.verify_enablement_overrides(tmp_path / "missing") == 1
        assert "is not a directory" in output_of(capfd)


class TestArnHelpers:
    def test_is_assumed_role(self) -> None:
        assert lib.is_assumed_role("arn:aws:sts::123456789012:assumed-role/MyRole/session-123")
        assert not lib.is_assumed_role("arn:aws:iam::123456789012:role/MyRole")
        assert not lib.is_assumed_role("arn:aws:iam::123456789012:user/developer")

    def test_extract_role_name(self) -> None:
        assert (
            lib.extract_role_name("arn:aws:sts::123456789012:assumed-role/GcoDeployer/abc")
            == "GcoDeployer"
        )
        assert (
            lib.extract_role_name(
                "arn:aws:sts::111111111111:assumed-role/My_Complex-Role/user@corp.com"
            )
            == "My_Complex-Role"
        )
        # A line that does not match is returned unchanged, as sed would.
        assert lib.extract_role_name("arn:aws:iam::123456789012:role/MyRole") == (
            "arn:aws:iam::123456789012:role/MyRole"
        )

    def test_build_role_arn(self) -> None:
        assert (
            lib.build_role_arn("GcoDeployer", "123456789012")
            == "arn:aws:iam::123456789012:role/GcoDeployer"
        )


#: An aws that answers the account lookup with $ACCOUNT and the EKS endpoint
#: lookup with $ENDPOINT; $AWS_STATUS makes every call fail with that status.
FAKE_AWS = """
import os, sys
if os.environ.get("AWS_STATUS"):
    sys.exit(int(os.environ["AWS_STATUS"]))
if sys.argv[1:2] == ["eks"]:
    print(os.environ.get("ENDPOINT", "https://expected.eks.example"))
else:
    print(os.environ.get("ACCOUNT", "123456789012"))
"""

#: A kubectl whose `config view` prints $SERVER (or fails with $KUBECTL_STATUS).
FAKE_KUBECTL_SERVER = """
import os, sys
if os.environ.get("KUBECTL_STATUS"):
    sys.exit(int(os.environ["KUBECTL_STATUS"]))
sys.stdout.write(os.environ.get("SERVER", "https://expected.eks.example"))
"""

SHA_ZERO = "0123456789abcdef0123456789abcdef01234567"


class TestGitGuard:
    def test_no_op_without_an_expected_sha(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert lib.verify_recording_git_state(tmp_path) == 0
        assert output_of(capfd) == ""

    @pytest.mark.parametrize("sha", ["abc123", "z" * 40, SHA_ZERO + "0"])
    def test_rejects_a_short_or_non_hexadecimal_sha(
        self,
        sha: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("GCO_EXPECTED_GIT_SHA", sha)
        assert lib.verify_recording_git_state(tmp_path) == 1
        assert "must be a full 40-character hexadecimal SHA" in output_of(capfd)

    def test_rejects_a_directory_that_is_not_a_repository(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        monkeypatch.setenv("GCO_EXPECTED_GIT_SHA", SHA_ZERO)
        assert lib.verify_recording_git_state(plain) == 1
        assert f"Unable to resolve git HEAD in {plain}." in output_of(capfd)

    def test_rejects_a_checkout_at_another_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "repo"
        init_repo(repo, {"source.txt": "tracked\n"})
        monkeypatch.setenv("GCO_EXPECTED_GIT_SHA", SHA_ZERO)
        assert lib.verify_recording_git_state(repo) == 1
        assert "Git HEAD does not match GCO_EXPECTED_GIT_SHA." in output_of(capfd)

    def test_accepts_the_exact_commit_in_either_case_and_the_allowed_outputs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        sha = init_repo(repo, {"source.txt": "tracked\n"})
        monkeypatch.setenv("GCO_EXPECTED_GIT_SHA", sha.upper())
        assert lib.verify_recording_git_state(repo) == 0
        (repo / "demo").mkdir()
        (repo / "demo" / "deploy.cast").write_text("new\n", encoding="utf-8")
        assert lib.verify_recording_git_state(repo, "demo/deploy.cast") == 0

    def test_names_every_unexpected_dirty_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "repo"
        sha = init_repo(repo, {"source.txt": "tracked\n", "other.txt": "tracked\n"})
        (repo / "source.txt").write_text("changed\n", encoding="utf-8")
        (repo / "new.txt").write_text("untracked\n", encoding="utf-8")
        monkeypatch.setenv("GCO_EXPECTED_GIT_SHA", sha)
        assert lib.verify_recording_git_state(repo, "other.txt") == 1
        assert "Unexpected dirty paths for guarded recording: source.txt, new.txt" in output_of(
            capfd
        )

    def test_rejects_a_rename_whose_source_is_not_allowed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "repo"
        sha = init_repo(repo, {"source.txt": "tracked source\n"})
        (repo / "demo").mkdir()
        git(repo, "mv", "source.txt", "demo/deploy.cast")
        monkeypatch.setenv("GCO_EXPECTED_GIT_SHA", sha)
        assert lib.verify_recording_git_state(repo, "demo/deploy.cast") == 1
        text = output_of(capfd)
        assert "source.txt" in text
        assert "demo/deploy.cast" not in text.split(":", 1)[1]

    def test_reports_a_worktree_it_cannot_inspect(
        self,
        tmp_path: Path,
        fakes: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        repo = tmp_path / "repo"
        sha = init_repo(repo, {"source.txt": "tracked\n"})
        fake(
            fakes,
            "git",
            f"""
import os, sys
if "status" in sys.argv:
    sys.exit(128)
os.execv({shutil.which("git")!r}, ["git", *sys.argv[1:]])
""",
        )
        monkeypatch.setenv("GCO_EXPECTED_GIT_SHA", sha)
        assert lib.verify_recording_git_state(repo) == 1
        assert f"Unable to inspect git worktree state in {repo}." in output_of(capfd)


class TestAccountGuard:
    def test_no_op_without_an_expected_account(
        self, fakes: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fake(
            fakes,
            "aws",
            "import sys\nsys.stderr.write('aws must not be called\\n')\nsys.exit(97)\n",
        )
        assert lib.verify_recording_aws_account() == 0
        assert output_of(capfd) == ""

    @pytest.mark.parametrize("account", ["12345", "1234567890123", "12345678901a", "١٢٣٤٥٦٧٨٩٠١٢"])
    def test_rejects_an_account_that_is_not_twelve_ascii_digits(
        self, account: str, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("GCO_EXPECTED_ACCOUNT_ID", account)
        assert lib.verify_recording_aws_account() == 1
        assert "must contain exactly 12 digits" in output_of(capfd)

    def test_fails_closed_when_sts_cannot_answer(
        self, fakes: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fake(fakes, "aws", FAKE_AWS)
        monkeypatch.setenv("AWS_STATUS", "255")
        monkeypatch.setenv("GCO_EXPECTED_ACCOUNT_ID", "123456789012")
        assert lib.verify_recording_aws_account() == 1
        assert "Unable to resolve the active AWS account through STS." in output_of(capfd)

    def test_rejects_another_active_account_and_accepts_the_expected_one(
        self, fakes: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fake(fakes, "aws", FAKE_AWS)
        monkeypatch.setenv("GCO_EXPECTED_ACCOUNT_ID", "123456789012")
        monkeypatch.setenv("ACCOUNT", "999988887777")
        assert lib.verify_recording_aws_account() == 1
        assert "Active AWS account does not match GCO_EXPECTED_ACCOUNT_ID." in output_of(capfd)
        monkeypatch.setenv("ACCOUNT", "123456789012")
        assert lib.verify_recording_aws_account() == 0


class TestLegacyAuthorization:
    def test_requires_explicit_consent_then_the_sha_then_the_account(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert lib.verify_legacy_live_recording_authorization(tmp_path) == 1
        assert "GCO_RECORDING_LIVE=1" in output_of(capfd)
        monkeypatch.setenv("GCO_RECORDING_LIVE", "1")
        assert lib.verify_legacy_live_recording_authorization(tmp_path) == 1
        assert "GCO_EXPECTED_GIT_SHA is required for a live legacy recording." in output_of(capfd)
        monkeypatch.setenv("GCO_EXPECTED_GIT_SHA", SHA_ZERO)
        assert lib.verify_legacy_live_recording_authorization(tmp_path) == 1
        assert "GCO_EXPECTED_ACCOUNT_ID is required for a live legacy recording." in output_of(
            capfd
        )

    def test_allows_only_the_six_generated_assets_and_then_checks_the_account(
        self,
        tmp_path: Path,
        fakes: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        repo = tmp_path / "repo"
        sha = init_repo(
            repo, {"source.txt": "source\n", "demo/autopilot-codex.cast": "autopilot\n"}
        )
        (repo / "demo" / "deploy.cast").write_text("new deploy cast\n", encoding="utf-8")
        (repo / "demo" / "live_demo.gif").write_text("new live gif\n", encoding="utf-8")
        fake(fakes, "aws", FAKE_AWS)
        monkeypatch.setenv("GCO_RECORDING_LIVE", "1")
        monkeypatch.setenv("GCO_EXPECTED_GIT_SHA", sha)
        monkeypatch.setenv("GCO_EXPECTED_ACCOUNT_ID", "123456789012")
        assert lib.verify_legacy_live_recording_authorization(repo) == 0
        monkeypatch.setenv("ACCOUNT", "999988887777")
        assert lib.verify_legacy_live_recording_authorization(repo) == 1
        monkeypatch.delenv("ACCOUNT")
        (repo / "demo" / "autopilot-codex.cast").write_text("changed\n", encoding="utf-8")
        assert lib.verify_legacy_live_recording_authorization(repo) == 1
        assert "autopilot-codex.cast" in output_of(capfd)


class TestKubeContextGuard:
    def test_must_match_the_authorized_endpoint_up_to_one_trailing_slash(
        self, fakes: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fake(fakes, "aws", FAKE_AWS)
        fake(fakes, "kubectl", FAKE_KUBECTL_SERVER)
        monkeypatch.setenv("SERVER", "https://expected.eks.example/")
        assert lib.verify_recording_kube_context("gco-us-east-1", "us-east-1") == 0
        monkeypatch.setenv("SERVER", "https://wrong.eks.example")
        assert lib.verify_recording_kube_context("gco-us-east-1", "us-east-1") == 1
        assert "does not match the authorized GCO EKS cluster" in output_of(capfd)

    def test_fails_closed_when_the_eks_endpoint_cannot_be_resolved(
        self, fakes: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fake(fakes, "aws", FAKE_AWS)
        fake(
            fakes,
            "kubectl",
            "import sys\nsys.stderr.write('kubectl must not be consulted first\\n')\nsys.exit(97)\n",
        )
        monkeypatch.setenv("AWS_STATUS", "254")
        assert lib.verify_recording_kube_context("gco-us-east-1", "us-east-1") == 1
        text = output_of(capfd)
        assert "Unable to resolve the expected EKS endpoint for recording." in text
        assert "kubectl must not be consulted first" not in text

    def test_fails_closed_when_kubectl_cannot_report_its_server(
        self, fakes: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fake(fakes, "aws", FAKE_AWS)
        fake(fakes, "kubectl", FAKE_KUBECTL_SERVER)
        monkeypatch.setenv("KUBECTL_STATUS", "1")
        assert lib.verify_recording_kube_context("gco-us-east-1", "us-east-1") == 1
        assert "Unable to resolve the active kubectl server." in output_of(capfd)

    @pytest.mark.parametrize("endpoint", ["None", ""])
    def test_rejects_an_eks_lookup_that_answers_none_or_nothing(
        self,
        endpoint: str,
        fakes: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        fake(fakes, "aws", FAKE_AWS)
        fake(fakes, "kubectl", FAKE_KUBECTL_SERVER)
        monkeypatch.setenv("ENDPOINT", endpoint)
        monkeypatch.setenv("SERVER", endpoint)
        assert lib.verify_recording_kube_context("gco-us-east-1", "us-east-1") == 1
        assert "does not match the authorized GCO EKS cluster" in output_of(capfd)


ACQUIRE_IN_ANOTHER_PROCESS = """
import sys
sys.path.insert(0, sys.argv[1])
import lib_demo
lock = lib_demo.LegacyRecordingLock()
status = lock.acquire(sys.argv[2])
if status == 0 and sys.argv[3] == "release":
    status = lock.release()
sys.exit(status)
"""


def other_process(repo: Path, then: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", ACQUIRE_IN_ANOTHER_PROCESS, str(DEMO_DIR), str(repo), then],
        capture_output=True,
        text=True,
        check=False,
    )


def lock_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "lock-repo"
    repo.mkdir()
    git(repo, "init", "-q")
    return repo


def owner_files(repo: Path) -> list[Path]:
    return sorted((repo / ".git").glob("gco-legacy-recording.lock.owner.*"))


class TestRecorderLock:
    def test_the_lock_serializes_processes_and_releases_cleanly(self, tmp_path: Path) -> None:
        repo = lock_repo(tmp_path)
        lock = lib.LegacyRecordingLock()
        assert lock.acquire(repo) == 0
        assert Path(lock.lock_file).is_file()
        assert Path(lock.owner_file).is_file()
        assert os.path.samefile(lock.owner_file, lock.lock_file)
        assert (
            Path(lock.owner_file).read_text(encoding="utf-8") == f"pid={os.getpid()}\nrepo={repo}\n"
        )
        assert Path(lock.owner_file).stat().st_mode & 0o777 == 0o600
        rival = other_process(repo, "hold")
        assert rival.returncode == 1
        assert "Another legacy demo recorder holds" in rival.stderr
        assert os.path.samefile(lock.owner_file, lock.lock_file)
        lock_file, owner_file = lock.lock_file, lock.owner_file
        assert lock.release() == 0
        assert not Path(lock_file).exists()
        assert not Path(owner_file).exists()
        assert (lock.lock_file, lock.owner_file) == ("", "")
        assert other_process(repo, "release").returncode == 0
        assert owner_files(repo) == []

    def test_the_lock_lives_in_the_common_directory_of_a_linked_worktree(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "main"
        init_repo(repo, {"a.txt": "a\n"})
        linked = tmp_path / "linked"
        git(repo, "worktree", "add", "-q", "--detach", str(linked))
        lock = lib.LegacyRecordingLock()
        assert lock.acquire(linked) == 0
        assert Path(lock.lock_file).parent == (repo / ".git").resolve()
        assert other_process(repo, "hold").returncode == 1
        assert lock.release() == 0

    @pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
    @pytest.mark.parametrize("phase", ["before", "after"])
    def test_a_handled_signal_around_the_atomic_link_leaves_nothing_behind(
        self, signum: int, phase: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = lock_repo(tmp_path)
        real_link = os.link

        def link_with_signal(source: str, destination: str) -> None:
            if phase == "after":
                real_link(source, destination)
            os.kill(os.getpid(), signum)

        monkeypatch.setattr(lib.os, "link", link_with_signal)
        lock = lib.LegacyRecordingLock()
        stopped: list[int] = []
        with lib.signal_exits():
            try:
                lock.acquire(repo)
            except lib.DemoExit as exit_:
                stopped.append(exit_.code)
            finally:
                released = lock.release()
        assert stopped == [128 + signum]
        assert released == 0
        assert not (repo / ".git" / "gco-legacy-recording.lock").exists()
        assert owner_files(repo) == []

    def test_the_lock_needs_a_git_repository(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        assert lib.LegacyRecordingLock().acquire(plain) == 1
        assert "Unable to resolve the Git common directory for recording lock." in output_of(capfd)

    def test_a_relative_common_directory_that_does_not_exist_is_refused(
        self, tmp_path: Path, fakes: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fake(fakes, "git", "print('.git-elsewhere')\n")
        assert lib.LegacyRecordingLock().acquire(tmp_path) == 1
        assert "Unable to canonicalize the Git common directory for recording lock." in output_of(
            capfd
        )

    def test_an_owner_file_that_cannot_be_created_registers_nothing(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        repo = lock_repo(tmp_path)
        (repo / ".git").chmod(0o555)
        try:
            if os.access(repo / ".git", os.W_OK):
                pytest.skip("this user can write to a read-only directory")
            lock = lib.LegacyRecordingLock()
            assert lock.acquire(repo) == 1
            assert "Unable to create recording lock owner file:" in output_of(capfd)
            assert (lock.lock_file, lock.owner_file) == ("", "")
        finally:
            (repo / ".git").chmod(0o755)

    def test_release_reports_an_owner_file_it_cannot_remove(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        repo = lock_repo(tmp_path)
        lock = lib.LegacyRecordingLock()
        assert lock.acquire(repo) == 0
        lock_file, owner_file = lock.lock_file, lock.owner_file
        real_unlink = os.unlink

        def unlink(path: str, *args: object, **kwargs: object) -> None:
            if ".owner." in str(path):
                raise PermissionError(1, "Operation not permitted", str(path))
            real_unlink(path)

        monkeypatch.setattr(lib.os, "unlink", unlink)
        assert lock.release() == 1
        assert f"Unable to remove recording lock owner file: {owner_file}" in output_of(capfd)
        # The shared lock itself was released before the owner file failed.
        assert not Path(lock_file).exists()
        assert Path(owner_file).exists()

    def test_release_reports_a_lock_it_cannot_remove(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        repo = lock_repo(tmp_path)
        lock = lib.LegacyRecordingLock()
        assert lock.acquire(repo) == 0
        real_unlink = os.unlink

        def unlink(path: str, *args: object, **kwargs: object) -> None:
            if str(path).endswith("/gco-legacy-recording.lock"):
                raise PermissionError(1, "Operation not permitted", str(path))
            real_unlink(path)

        monkeypatch.setattr(lib.os, "unlink", unlink)
        assert lock.release() == 1
        assert f"Unable to release legacy recording lock: {lock.lock_file}" in output_of(capfd)
        assert Path(lock.lock_file).exists()

    def test_release_is_a_no_op_when_nothing_was_acquired(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        removed: list[str] = []
        monkeypatch.setattr(lib.os, "unlink", removed.append)
        assert lib.LegacyRecordingLock().release() == 0
        assert removed == []
        assert output_of(capfd) == ""

    def test_release_never_removes_a_lock_another_process_owns(self, tmp_path: Path) -> None:
        repo = lock_repo(tmp_path)
        lock = lib.LegacyRecordingLock()
        assert lock.acquire(repo) == 0
        # Another owner's lock replaced ours (ours was cleaned up by hand).
        os.unlink(lock.lock_file)
        Path(lock.lock_file).write_text("pid=1\n", encoding="utf-8")
        lock_file = lock.lock_file
        assert lock.release() == 0
        assert Path(lock_file).read_text(encoding="utf-8") == "pid=1\n"
        assert owner_files(repo) == []


class TestSanitizeCast:
    def test_a_single_account_id_becomes_zeros(self, tmp_path: Path) -> None:
        cast = write_cast(
            tmp_path / "c.cast", [0.0, "o", "arn:aws:eks:us-east-1:123456789012:cluster/test"]
        )
        lib.sanitize_cast(cast)
        text = cast.read_text(encoding="utf-8")
        assert "000000000000" in text
        assert "123456789012" not in text

    def test_every_occurrence_across_many_lines_is_replaced(self, tmp_path: Path) -> None:
        cast = write_cast(
            tmp_path / "c.cast",
            [0.0, "o", "arn:aws:sqs:us-east-1:111122223333:q1"],
            [0.1, "o", "arn:aws:s3:::bucket-444455556666"],
            [0.2, "o", "111122223333.dkr.ecr.us-east-1.amazonaws.com/repo:tag"],
            [0.3, "o", "arn:aws:iam::999988887777:role/gco-role"],
        )
        lib.sanitize_cast(cast)
        text = cast.read_text(encoding="utf-8")
        for account in ("111122223333", "444455556666", "999988887777"):
            assert account not in text
        assert text.count("000000000000") == 4

    def test_identifiers_split_across_output_events_are_redacted(self, tmp_path: Path) -> None:
        cast = write_cast(
            tmp_path / "c.cast",
            [0.1, "o", "account 123456"],
            [0.2, "o", "789012 key AKIAABCDEFGH"],
            [0.3, "o", "IJKLMNOP done"],
            header=HEADER,
        )
        lib.sanitize_cast(cast)
        assert lib.verify_cast_sanitized(cast) == 0
        stream = rendered(cast)
        assert len(cast.read_text(encoding="utf-8").splitlines()) == 4
        assert "000000000000" in stream
        assert "REDACTED_AWS_ACCESS_KEY_ID" in stream
        assert "123456789012" not in stream
        assert "AKIA" + "ABCDEFGHIJKLMNOP" not in stream

    def test_complete_identifiers_hidden_by_adjacent_output_are_redacted(
        self, tmp_path: Path
    ) -> None:
        cast = write_cast(
            tmp_path / "c.cast",
            [0.1, "o", "123456789012"],
            [0.2, "o", "999988887777"],
            [0.3, "o", FAKE_KEY_ID],
            [0.4, "o", "Z"],
            header=HEADER,
        )
        lib.sanitize_cast(cast)
        assert lib.verify_cast_sanitized(cast) == 0
        text = cast.read_text(encoding="utf-8")
        for value in ("123456789012", "999988887777", FAKE_KEY_ID):
            assert value not in text

    def test_the_home_directory_folds_to_a_tilde_even_split_across_events(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cast = write_cast(
            tmp_path / "c.cast",
            [
                0.1,
                "o",
                "cwd /home/recording-user/gco status bar; /home/recording-user2/other is a different user",
            ],
            [0.2, "o", "~/gco already folded "],
            [0.3, "o", "/home/recording-"],
            [0.4, "o", "user/.gco/autopilot/opencode/opencode.json"],
            header=HEADER,
        )
        monkeypatch.setenv("HOME", "/home/recording-user/")
        lib.sanitize_cast(cast)
        assert lib.verify_cast_sanitized(cast) == 0
        stream = rendered(cast)
        assert "cwd ~/gco status bar;" in stream
        assert "/home/recording-user2/other is a different user" in stream
        assert "~/.gco/autopilot/opencode/opencode.json" in stream
        assert "/home/recording-user/" not in stream

    @pytest.mark.parametrize("home", ["/", None, "relative/home"])
    def test_a_root_unset_or_relative_home_is_ignored(
        self, home: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cast = write_cast(tmp_path / "c.cast", [0.0, "o", "/ and /root/.gco stay put"])
        if home is None:
            monkeypatch.delenv("HOME")
        else:
            monkeypatch.setenv("HOME", home)
        lib.sanitize_cast(cast)
        assert lib.verify_cast_sanitized(cast) == 0
        assert '"/ and /root/.gco stay put"' in cast.read_text(encoding="utf-8")

    def test_short_and_long_numbers_stay(self, tmp_path: Path) -> None:
        cast = write_cast(
            tmp_path / "c.cast",
            [1729800000.123, "o", "Deployed 42 stacks in 1800 seconds (year 2026)"],
            [0.0, "o", "1234567890123 is a 13-digit id"],
        )
        lib.sanitize_cast(cast)
        text = cast.read_text(encoding="utf-8")
        for kept in ("1729800000", "42 stacks", "1800 seconds", "year 2026", "1234567890123 is"):
            assert kept in text
        assert "000000000000" not in text

    def test_the_cast_is_rewritten_in_place_without_output(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        cast = write_cast(tmp_path / "c.cast", [0.0, "o", "account 123456789012"])
        os.utime(cast, (1, 1))
        lib.sanitize_cast(cast)
        assert cast.stat().st_mtime > 1
        assert output_of(capfd) == ""

    def test_non_output_documents_are_redacted_everywhere(self, tmp_path: Path) -> None:
        cast = write_cast(
            tmp_path / "c.cast",
            [0.1, "i", "123456789012\r"],
            [0.2, "o", "ok", "extra 123456789012"],
            header={**HEADER, "env": {"list": ["123456789012", {"k": FAKE_KEY_ID}]}},
        )
        lib.sanitize_cast(cast)
        lines = cast.read_text(encoding="utf-8").splitlines()
        assert (
            lines[0]
            == '{"version":2,"width":80,"height":24,"env":{"list":["000000000000",{"k":"REDACTED_AWS_ACCESS_KEY_ID"}]}}'
        )
        assert lines[1] == '[0.1,"i","000000000000\\r"]'
        # Fields after an output event's payload are not redacted, and the
        # verifier catches them, so the recording still fails closed.
        assert lines[2] == '[0.2,"o","ok","extra 123456789012"]'
        assert lib.verify_cast_sanitized(cast) == 1

    def test_a_missing_file_is_skipped_and_skip_sanitize_bypasses_the_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lib.sanitize_cast(tmp_path / "does-not-exist.cast")
        cast = write_cast(
            tmp_path / "c.cast", [0.0, "o", "arn:aws:eks:us-east-1:123456789012:cluster/test"]
        )
        monkeypatch.setenv("SKIP_SANITIZE", "1")
        lib.sanitize_cast(cast)
        assert "123456789012" in cast.read_text(encoding="utf-8")

    def test_an_invalid_cast_raises(self, tmp_path: Path) -> None:
        blank = tmp_path / "blank.cast"
        blank.write_text('{"version": 2}\n\n[0.1, "o", "x"]\n', encoding="utf-8")
        with pytest.raises(ValueError, match="blank line 2 is not valid cast NDJSON"):
            lib.sanitize_cast(blank)
        payload = write_cast(tmp_path / "payload.cast", [0.1, "o", 5])
        with pytest.raises(ValueError, match="output event 1 has a non-string payload"):
            lib.sanitize_cast(payload)
        with pytest.raises(ValueError, match="output event 1 has a non-string payload"):
            lib.verify_cast_sanitized(payload)

    def test_an_empty_cast_stays_empty(self, tmp_path: Path) -> None:
        cast = tmp_path / "empty.cast"
        cast.write_text("", encoding="utf-8")
        lib.sanitize_cast(cast)
        assert cast.read_text(encoding="utf-8") == ""
        assert lib.verify_cast_sanitized(cast) == 0


class TestVerifyCastSanitized:
    def test_skip_sanitize_bypasses_verification_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        cast = write_cast(tmp_path / "c.cast", [0.1, "o", "account 123456789012"])
        monkeypatch.setenv("SKIP_SANITIZE", "1")
        assert lib.verify_cast_sanitized(cast) == 0
        assert output_of(capfd) == ""
        monkeypatch.delenv("SKIP_SANITIZE")
        assert lib.verify_cast_sanitized(cast) == 1

    def test_a_missing_cast_fails_closed(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        cast = tmp_path / "never-recorded.cast"
        assert lib.verify_cast_sanitized(cast) == 1
        assert capfd.readouterr().err == f"Cannot verify missing cast file: {cast}\n"

    def test_adjacent_identifiers_are_counted_not_printed(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        cast = write_cast(
            tmp_path / "c.cast",
            [0.1, "o", "123456789012"],
            [0.2, "o", "999988887777"],
            [0.3, "o", FAKE_KEY_ID],
            [0.4, "o", "Z"],
            header=HEADER,
        )
        assert lib.verify_cast_sanitized(cast) == 1
        text = output_of(capfd)
        assert "2 account-ID pattern(s), 1 access-key-ID pattern(s)" in text
        assert "123456789012" not in text

    def test_an_unsanitized_split_identifier_is_caught(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        cast = write_cast(
            tmp_path / "c.cast", [0.1, "o", "account 123456"], [0.2, "o", "789012"], header=HEADER
        )
        assert lib.verify_cast_sanitized(cast) == 1
        assert "1 account-ID pattern(s)" in output_of(capfd)

    def test_a_cast_that_still_names_the_home_directory_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        cast = write_cast(
            tmp_path / "c.cast",
            [0.1, "o", "/home/recording-user/gco"],
            [0.2, "o", "/home/recording-user2/gco is fine"],
            header=HEADER,
        )
        monkeypatch.setenv("HOME", "/home/recording-user")
        assert lib.verify_cast_sanitized(cast) == 1
        # Counted once in its own event and once in the reconstructed stream.
        assert (
            "0 account-ID pattern(s), 0 access-key-ID pattern(s), 2 home-directory path(s) remain."
            in output_of(capfd)
        )


EMOJI = "\u2139 \u2705 \u2728 \U0001f4e6 \U0001f680"


class TestStripEmoji:
    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("\u2139 Submitting job to SQS", "i Submitting job to SQS"),
            ("\u2705 Deploy complete", "\u2713 Deploy complete"),
            ("\u2728 Ready", "* Ready"),
            ("\U0001f4e6 Package built", "[pkg] Package built"),
            ("\U0001f680 Launching", ">> Launching"),
            (
                "\u2139 start \u2705 \u2728 \U0001f4e6 \U0001f680 end",
                "i start \u2713 * [pkg] >> end",
            ),
        ],
    )
    def test_each_unsupported_codepoint_is_rewritten(
        self, source: str, expected: str, tmp_path: Path
    ) -> None:
        cast = tmp_path / "e.cast"
        cast.write_text(f'[0.0, "o", "{source}"]\n', encoding="utf-8")
        lib.strip_emoji_from_cast(cast)
        assert cast.read_text(encoding="utf-8") == f'[0.0, "o", "{expected}"]\n'

    def test_characters_menlo_renders_pass_through(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        cast = tmp_path / "e.cast"
        text = '[0.0, "o", "\u2713 check \u2717 cross \u26a0 warn \u25b8 step \u2192 arrow \u2501 \u2550"]\n'
        cast.write_text(text, encoding="utf-8")
        lib.strip_emoji_from_cast(cast)
        assert cast.read_text(encoding="utf-8") == text
        assert output_of(capfd) == ""

    def test_a_missing_file_is_skipped_and_skip_emoji_strip_bypasses_the_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lib.strip_emoji_from_cast(tmp_path / "does-not-exist.cast")
        cast = tmp_path / "e.cast"
        cast.write_text(f'[0.0, "o", "{EMOJI}"]\n', encoding="utf-8")
        monkeypatch.setenv("SKIP_EMOJI_STRIP", "1")
        lib.strip_emoji_from_cast(cast)
        assert EMOJI in cast.read_text(encoding="utf-8")


class TestRenderGif:
    def test_render_gif_passes_every_flag_and_the_positional_arguments(
        self, fakes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = logging_fake(fakes, tmp_path, monkeypatch, "agg")
        assert lib.render_gif("mycast.cast", "mygif.gif", "5", "dracula", "160", "42") == 0
        assert calls.read_text(encoding="utf-8") == (
            "--speed 5 --theme dracula --font-family Menlo,Monaco,Courier New --font-size 14 "
            "--cols 160 --rows 42 mycast.cast mygif.gif\n"
        )

    def test_demo_font_family_overrides_the_default_chain(
        self, fakes: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = logging_fake(fakes, tmp_path, monkeypatch, "agg")
        monkeypatch.setenv("DEMO_FONT_FAMILY", "Fira Code,Noto Color Emoji")
        lib.render_gif("c.cast", "o.gif", "2", "monokai", "120", "37")
        assert "--font-family Fira Code,Noto Color Emoji --font-size" in calls.read_text(
            encoding="utf-8"
        )

    def test_agg_failures_propagate_and_a_missing_agg_is_named(
        self,
        fakes: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        assert lib.render_gif("c.cast", "o.gif", "2", "monokai", "120", "37") == 127
        assert "agg: command not found" in output_of(capfd)
        logging_fake(fakes, tmp_path, monkeypatch, "agg")
        monkeypatch.setenv("STATUS", "3")
        assert lib.render_gif("c.cast", "o.gif", "2", "monokai", "120", "37") == 3

    def test_the_default_font_chain(self) -> None:
        chain = lib.DEMO_FONT_FAMILY_DEFAULT
        assert chain.split(",")[0] == "Menlo"
        assert "Monaco" in chain
        assert chain.endswith("Courier New")
        # agg/resvg cannot use bitmap colour-emoji fonts; missing glyphs are
        # rewritten in the cast instead.
        assert "Apple Color Emoji" not in chain
        assert "Noto Color Emoji" not in chain

    @pytest.mark.skipif(not shutil.which("agg"), reason="agg not installed")
    def test_the_legacy_116x36_default_renders_below_the_canvas_ceilings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import struct

        agg = shutil.which(
            "agg", path=os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"
        )
        if agg is None:
            pytest.skip("agg not installed")
        Path(tmp_path / "fakes").mkdir(exist_ok=True)
        (tmp_path / "fakes" / "agg").symlink_to(agg)
        cast = write_cast(
            tmp_path / "canvas.cast",
            [0.0, "o", "canvas headroom"],
            header={"version": 2, "width": 116, "height": 36},
        )
        gif = tmp_path / "canvas.gif"
        assert lib.render_gif(cast, gif, "3", "monokai", "116", "36") == 0
        width, height = struct.unpack_from("<HH", gif.read_bytes()[:10], 6)
        assert width < 1024
        assert height < 744


class Pair:
    """A staging directory with a new cast/GIF and a final directory, maybe with an old pair."""

    def __init__(self, tmp_path: Path, *, old: bool = True, new_gif: bool = True) -> None:
        self.stage = tmp_path / "stage"
        self.final = tmp_path / "final"
        self.stage.mkdir()
        self.final.mkdir()
        if old:
            (self.final / "demo.cast").write_text("old cast\n", encoding="utf-8")
            (self.final / "demo.gif").write_text("old gif\n", encoding="utf-8")
        (self.stage / "demo.cast").write_text("new cast\n", encoding="utf-8")
        if new_gif:
            (self.stage / "demo.gif").write_text("new gif\n", encoding="utf-8")

    def publish(self, publication: Any, *, gif: bool = True) -> int:
        staged_gif = str(self.stage / "demo.gif") if gif else ""
        return int(
            publication.publish(
                str(self.stage / "demo.cast"),
                staged_gif,
                str(self.final / "demo.cast"),
                str(self.final / "demo.gif"),
            )
        )

    def finals(self) -> tuple[str | None, str | None]:
        def read(name: str) -> str | None:
            path = self.final / name
            return path.read_text(encoding="utf-8").strip() if path.exists() else None

        return read("demo.cast"), read("demo.gif")


def failing(
    real: Callable[..., object], predicate: Callable[[str, str], bool]
) -> Callable[..., object]:
    """``real`` that raises OSError for the (source, destination) pairs ``predicate`` picks."""

    def wrapper(source: str, destination: str, *args: object, **kwargs: object) -> object:
        if predicate(str(source), str(destination)):
            raise OSError(5, "Input/output error", str(destination))
        return real(source, destination, *args, **kwargs)

    return wrapper


def failing_unlink(predicate: Callable[[str], bool]) -> Callable[..., None]:
    real = os.unlink

    def unlink(path: str, *args: object, **kwargs: object) -> None:
        if predicate(str(path)):
            raise PermissionError(1, "Operation not permitted", str(path))
        real(path, *args, **kwargs)  # type: ignore[arg-type]

    return unlink


class TestPublication:
    def test_a_prepared_pair_replaces_the_old_one(self, tmp_path: Path) -> None:
        pair = Pair(tmp_path)
        publication = lib.RecordingPublication()
        assert pair.publish(publication) == 0
        assert pair.finals() == ("new cast", "new gif")
        assert publication.complete and not publication.in_progress

    def test_skip_gif_mode_removes_the_old_gif_in_the_same_transaction(
        self, tmp_path: Path
    ) -> None:
        pair = Pair(tmp_path, new_gif=False)
        publication = lib.RecordingPublication()
        assert pair.publish(publication, gif=False) == 0
        assert pair.finals() == ("new cast", None)
        assert publication.complete and not publication.in_progress

    def test_a_failed_gif_rename_restores_both_originals(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pair = Pair(tmp_path)
        monkeypatch.setattr(
            lib.os, "replace", failing(os.replace, lambda s, d: s.endswith("stage/demo.gif"))
        )
        publication = lib.RecordingPublication()
        assert pair.publish(publication) == 1
        assert pair.finals() == ("old cast", "old gif")
        assert not publication.in_progress and not publication.complete

    def test_a_failed_cast_rename_restores_the_pair(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pair = Pair(tmp_path)
        monkeypatch.setattr(
            lib.os, "replace", failing(os.replace, lambda s, d: s.endswith("stage/demo.cast"))
        )
        assert pair.publish(lib.RecordingPublication()) == 1
        assert pair.finals() == ("old cast", "old gif")

    def test_a_nested_transaction_is_refused(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        pair = Pair(tmp_path)
        publication = lib.RecordingPublication()
        publication.in_progress = True
        assert pair.publish(publication) == 1
        assert "A recording publication transaction is already active." in output_of(capfd)

    def test_a_missing_staged_cast_or_gif_is_refused(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        stage = tmp_path / "stage"
        stage.mkdir()
        publication = lib.RecordingPublication()
        cast, gif = str(stage / "demo.cast"), str(stage / "demo.gif")
        assert (
            publication.publish(cast, "", str(tmp_path / "demo.cast"), str(tmp_path / "demo.gif"))
            == 1
        )
        assert f"Cannot publish missing staged cast: {cast}" in output_of(capfd)
        Path(cast).write_text("new cast\n", encoding="utf-8")
        assert (
            publication.publish(cast, gif, str(tmp_path / "demo.cast"), str(tmp_path / "demo.gif"))
            == 1
        )
        assert f"Cannot publish missing staged GIF: {gif}" in output_of(capfd)

    def test_a_directory_destination_is_refused(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        pair = Pair(tmp_path, old=False, new_gif=False)
        (pair.final / "demo.gif").mkdir()
        assert pair.publish(lib.RecordingPublication(), gif=False) == 1
        assert "Recording publication destinations must be files." in output_of(capfd)

    @pytest.mark.parametrize("backup", [".previous-cast", ".previous-gif"])
    def test_the_finals_stay_when_a_backup_cannot_be_taken(
        self, backup: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pair = Pair(tmp_path)
        monkeypatch.setattr(
            lib.shutil, "copy2", failing(lib.shutil.copy2, lambda s, d: d.endswith(backup))
        )
        publication = lib.RecordingPublication()
        assert pair.publish(publication) == 1
        assert pair.finals() == ("old cast", "old gif")
        # The transaction never opened, so there is nothing to roll back.
        assert not publication.in_progress

    def test_a_cast_rename_failure_whose_rollback_fails_too_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        pair = Pair(tmp_path, new_gif=False)
        (pair.final / "demo.gif").unlink()
        monkeypatch.setattr(
            lib.os, "replace", failing(os.replace, lambda s, d: s.endswith("stage/demo.cast"))
        )
        monkeypatch.setattr(
            lib.shutil, "copy2", failing(lib.shutil.copy2, lambda s, d: d.endswith(".restore-cast"))
        )
        publication = lib.RecordingPublication()
        assert pair.publish(publication, gif=False) == 1
        assert "Recording publication failed and rollback could not complete." in output_of(capfd)
        assert publication.in_progress

    def test_a_first_publication_that_fails_removes_what_it_placed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        pair = Pair(tmp_path, old=False)
        monkeypatch.setattr(
            lib.os, "replace", failing(os.replace, lambda s, d: s.endswith("stage/demo.gif"))
        )
        assert pair.publish(lib.RecordingPublication()) == 1
        assert pair.finals() == (None, None)
        # And when even that removal fails, the caller hears rollback failed.
        (pair.stage / "demo.cast").write_text("new cast\n", encoding="utf-8")
        monkeypatch.setattr(lib.os, "unlink", failing_unlink(lambda p: "/final/demo." in p))
        assert pair.publish(lib.RecordingPublication()) == 1
        assert "Recording publication failed and rollback could not complete." in output_of(capfd)

    def test_a_stale_gif_that_cannot_be_removed_rolls_the_cast_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        pair = Pair(tmp_path, new_gif=False)
        monkeypatch.setattr(
            lib.os, "unlink", failing_unlink(lambda p: p.endswith("/final/demo.gif"))
        )
        assert pair.publish(lib.RecordingPublication(), gif=False) == 1
        assert pair.finals() == ("old cast", "old gif")
        # With the restore copy failing too, rollback cannot complete.
        (pair.stage / "demo.cast").write_text("new cast\n", encoding="utf-8")
        monkeypatch.setattr(
            lib.shutil, "copy2", failing(lib.shutil.copy2, lambda s, d: d.endswith(".restore-cast"))
        )
        assert pair.publish(lib.RecordingPublication(), gif=False) == 1
        assert "Recording publication failed and rollback could not complete." in output_of(capfd)

    def test_rollback_is_a_no_op_outside_a_transaction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        touched: list[object] = []
        monkeypatch.setattr(lib.os, "replace", lambda *a: touched.append(a))
        monkeypatch.setattr(lib.os, "unlink", lambda *a: touched.append(a))
        monkeypatch.setattr(lib.shutil, "copy2", lambda *a: touched.append(a))
        assert lib.RecordingPublication().rollback() == 0
        assert touched == []

    def test_a_restore_copy_that_cannot_be_renamed_keeps_the_backup_for_a_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        pair = Pair(tmp_path)
        monkeypatch.setattr(
            lib.os,
            "replace",
            failing(os.replace, lambda s, d: s.endswith(("stage/demo.gif", ".restore-cast"))),
        )
        publication = lib.RecordingPublication()
        assert pair.publish(publication) == 1
        assert "Recording publication failed and rollback could not complete." in output_of(capfd)
        assert (pair.stage / ".previous-cast").read_text(encoding="utf-8") == "old cast\n"
        # The retry the exit handling makes succeeds once renames work again.
        monkeypatch.setattr(lib.os, "replace", REAL_REPLACE)
        assert publication.rollback() == 0
        assert pair.finals() == ("old cast", "old gif")
        assert not publication.in_progress

    def test_rollback_restores_the_cast_even_when_the_gif_restore_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        pair = Pair(tmp_path)
        monkeypatch.setattr(
            lib.os, "replace", failing(os.replace, lambda s, d: s.endswith("stage/demo.gif"))
        )
        monkeypatch.setattr(
            lib.shutil, "copy2", failing(lib.shutil.copy2, lambda s, d: d.endswith(".restore-gif"))
        )
        assert pair.publish(lib.RecordingPublication()) == 1
        assert "Recording publication failed and rollback could not complete." in output_of(capfd)
        assert pair.finals() == ("old cast", "old gif")

    def test_leftovers_of_an_earlier_attempt_are_cleared_first(self, tmp_path: Path) -> None:
        pair = Pair(tmp_path)
        for leftover in (".previous-cast", ".previous-gif", ".restore-cast", ".restore-gif"):
            (pair.stage / leftover).write_text("stale\n", encoding="utf-8")
        assert pair.publish(lib.RecordingPublication()) == 0
        assert (pair.stage / ".previous-cast").read_text(encoding="utf-8") == "old cast\n"
        assert not (pair.stage / ".restore-cast").exists()

    def test_a_staged_cast_without_a_directory_stages_in_the_current_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        Path("demo.cast").write_text("new cast\n", encoding="utf-8")
        publication = lib.RecordingPublication()
        assert publication.publish("demo.cast", "", "final.cast", "final.gif") == 0
        assert publication.stage_dir == "."
        assert Path("final.cast").read_text(encoding="utf-8") == "new cast\n"


class TestRecorderMachinery:
    def test_preflight_lines_and_results(self, capfd: pytest.CaptureFixture[str]) -> None:
        preflight = lib.Preflight()
        preflight.ok("good")
        preflight.fail("bad", "do this")
        preflight.warn("meh", "consider that")
        preflight.print_results()
        rule = "─" * 62
        assert capfd.readouterr().out == (
            "  ✓ good\n  ✗ bad\n    Fix: do this\n  ! meh\n    consider that\n"
            f"  {rule}\n  Results:  1 passed  1 failed  1 warnings\n  {rule}\n"
        )
        assert (preflight.passed, preflight.failed, preflight.warnings) == (1, 1, 1)

    def test_a_failed_preflight_verdict_ends_the_recorder(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        passing = lib.Preflight()
        lib.print_preflight_verdict(passing)
        assert "Fix the issues" not in output_of(capfd)
        failing_preflight = lib.Preflight()
        failing_preflight.fail("x", "y")
        with pytest.raises(lib.DemoExit) as stopped:
            lib.print_preflight_verdict(failing_preflight)
        assert stopped.value.code == 1
        assert "Fix the issues above before recording." in output_of(capfd)

    @pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
    def test_signal_exits_turns_a_signal_into_its_shell_status_and_restores_handlers(
        self, signum: int
    ) -> None:
        before = signal.getsignal(signum)
        with lib.signal_exits(), pytest.raises(lib.DemoExit) as stopped:
            os.kill(os.getpid(), signum)
        assert stopped.value.code == 128 + signum
        assert signal.getsignal(signum) == before

    def test_ignore_signals_ignores_the_handled_signals(self) -> None:
        with lib.signal_exits():
            lib.ignore_signals()
            for signum in lib.HANDLED_SIGNALS:
                assert signal.getsignal(signum) == signal.SIG_IGN
                os.kill(os.getpid(), signum)

    def test_disk_space_is_a_warning_below_100_megabytes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert lib.available_megabytes(tmp_path / "missing") == 0
        assert lib.available_megabytes(tmp_path) > 0
        preflight = lib.Preflight()
        lib.check_disk_space(preflight, tmp_path, "Free up space")
        monkeypatch.setattr(lib, "available_megabytes", lambda path: 42)
        lib.check_disk_space(preflight, tmp_path, "Free up space")
        text = output_of(capfd)
        assert "MB available" in text
        assert "! Low disk space: 42 MB\n    Free up space" in text
        assert (preflight.passed, preflight.warnings) == (1, 1)

    def test_human_size_is_dus_first_field(self, tmp_path: Path) -> None:
        sample = tmp_path / "sample.bin"
        sample.write_bytes(b"x" * 5000)
        status, size = lib.human_size(sample)
        assert status == 0
        assert size and "\t" not in size and str(sample) not in size
        assert lib.human_size(tmp_path / "missing")[0] != 0

    def test_remove_tree_reports_what_it_could_not_remove(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert lib.remove_tree(str(tmp_path / "never-created"))
        tree = tmp_path / "tree"
        (tree / "sub").mkdir(parents=True)
        (tree / "sub" / "keep").write_text("x", encoding="utf-8")
        (tree / "gone").write_text("x", encoding="utf-8")
        monkeypatch.setattr(lib.os, "unlink", failing_unlink(lambda p: p.endswith("keep")))
        assert not lib.remove_tree(str(tree))
        assert f"Unable to remove {tree}:" in output_of(capfd)
        assert (tree / "sub" / "keep").exists()
        assert not (tree / "gone").exists()

    def test_recording_repo_root_resolves_the_override_or_the_scripts_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert lib.recording_repo_root(str(DEMO_DIR / "record_deploy.py")) == str(REPO_ROOT)
        monkeypatch.setenv("GCO_RECORDING_REPO_ROOT", str(tmp_path / "x" / ".."))
        assert lib.recording_repo_root(str(DEMO_DIR / "record_deploy.py")) == str(tmp_path)
        monkeypatch.setenv("GCO_RECORDING_REPO_ROOT", str(tmp_path / "missing"))
        with pytest.raises(lib.DemoExit):
            lib.recording_repo_root(str(DEMO_DIR / "record_deploy.py"))
        assert "The checkout to record does not exist" in output_of(capfd)

    def test_env_or_treats_an_empty_value_as_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DEMO_COLS", "")
        assert lib.env_or("DEMO_COLS", "116") == "116"
        monkeypatch.setenv("DEMO_COLS", "90")
        assert lib.env_or("DEMO_COLS", "116") == "90"

    def test_cli_importable_runs_the_checkouts_cli_main(self, tmp_path: Path) -> None:
        # The checkout's own cli package comes first on the interpreter's path.
        (tmp_path / "cli").mkdir()
        (tmp_path / "cli" / "__init__.py").write_text("", encoding="utf-8")
        (tmp_path / "cli" / "main.py").write_text(
            "raise ImportError('broken checkout')\n", encoding="utf-8"
        )
        assert not lib.cli_importable(str(tmp_path))
        (tmp_path / "cli" / "main.py").write_text("def main():\n    return 0\n", encoding="utf-8")
        assert lib.cli_importable(str(tmp_path))

    def test_the_override_preflight_line(
        self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        preflight = lib.Preflight()
        lib.check_enablement_overrides(preflight, str(REPO_ROOT), "fix")
        monkeypatch.setenv("GCO_DEMO_ENABLE", "valkey")
        lib.check_enablement_overrides(preflight, str(REPO_ROOT), "fix")
        monkeypatch.setenv("GCO_DEMO_ENABLE", "valkeyy")
        lib.check_enablement_overrides(preflight, str(REPO_ROOT), "use the right names")
        monkeypatch.setattr(lib.sys, "executable", "")
        lib.check_enablement_overrides(preflight, str(REPO_ROOT), "fix")
        text = output_of(capfd)
        assert "✓ No run-scoped overrides (cdk.json defaults apply)" in text
        assert "✓ Run-scoped enablement overrides valid (valkey)" in text
        assert (
            "✗ GCO_DEMO_ENABLE names an unknown feature or chart\n    Fix: use the right names"
            in text
        )
        assert "✗ Cannot validate GCO_DEMO_ENABLE\n    Fix: python3 must be available" in text

    def test_the_cast_passes_end_the_recorder_on_a_cast_that_stays_unsafe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        cast = write_cast(tmp_path / "c.cast", [0.1, "o", f"key {FAKE_KEY_ID} \u2705"])
        lib.check_cast_passes(str(cast), "sanitized", "stripped")
        assert capfd.readouterr().out == "sanitized\nstripped\n"
        assert "REDACTED_AWS_ACCESS_KEY_ID \u2713" in cast.read_text(encoding="utf-8")
        unsafe = write_cast(tmp_path / "u.cast", [0.1, "o", "ok", f"extra {FAKE_KEY_ID}"])
        with pytest.raises(lib.DemoExit):
            lib.check_cast_passes(str(unsafe), "sanitized", "stripped")

    def test_publish_pair_prints_what_it_published_and_stops_on_a_failure(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        pair = Pair(tmp_path)
        session = lib.RecordingSession()
        lib.publish_pair(
            session,
            str(pair.stage / "demo.cast"),
            str(pair.stage / "demo.gif"),
            str(pair.final / "demo.cast"),
            str(pair.final / "demo.gif"),
        )
        text = output_of(capfd)
        assert f"✓ Recording pair published: {pair.final / 'demo.cast'}\n  Size: " in text
        assert f"✓ GIF published: {pair.final / 'demo.gif'}\n  Size: " in text
        with pytest.raises(lib.DemoExit) as stopped:
            lib.publish_pair(
                session,
                str(pair.stage / "missing.cast"),
                "",
                str(pair.final / "demo.cast"),
                str(pair.final / "demo.gif"),
            )
        assert stopped.value.code == 1

    def test_the_recorded_command_names_the_wrapper_through_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(lib.sys, "executable", "/opt/python with space/bin/python3")
        assert (
            lib.recorded_command()
            == "'/opt/python with space/bin/python3' \"$GCO_RECORDING_WRAPPER\""
        )

    def test_session_cleanup_removes_the_kubeconfig_staging_and_lock(self, tmp_path: Path) -> None:
        repo = lock_repo(tmp_path)
        session = lib.RecordingSession()
        assert session.lock.acquire(repo) == 0
        staging = tmp_path / "staging"
        staging.mkdir()
        session.tmp_dir = str(staging)
        session.kubeconfig = str(staging / "kubeconfig")
        Path(session.kubeconfig).write_text("credentials\n", encoding="utf-8")
        Path(session.kubeconfig + ".tmp").write_text("partial\n", encoding="utf-8")
        with lib.signal_exits():
            assert session.cleanup(0) == 0
        assert not staging.exists()
        assert owner_files(repo) == []
        with lib.signal_exits():
            assert lib.RecordingSession().cleanup(7) == 7

    def test_session_cleanup_turns_every_failure_into_status_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        staging = tmp_path / "staging"
        staging.mkdir()
        session = lib.RecordingSession()
        session.tmp_dir = str(staging)
        session.kubeconfig = str(staging / "kubeconfig")
        Path(session.kubeconfig).write_text("credentials\n", encoding="utf-8")
        monkeypatch.setattr(lib.os, "unlink", failing_unlink(lambda p: p.endswith("kubeconfig")))
        with lib.signal_exits():
            assert session.cleanup(0) == 1
        assert "Unable to remove the staged credential-bearing kubeconfig." in output_of(capfd)

    def test_session_cleanup_keeps_staging_when_rollback_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        staging = tmp_path / "staging"
        staging.mkdir()
        session = lib.RecordingSession()
        session.tmp_dir = str(staging)
        monkeypatch.setattr(session.publication, "rollback", lambda: 1)
        monkeypatch.setattr(session.lock, "release", lambda: 1)
        with lib.signal_exits():
            assert session.cleanup(0) == 1
        assert (
            f"Recording publication rollback failed; preserving staging at {staging}."
            in output_of(capfd)
        )
        assert staging.exists()

    def test_run_recorder_maps_exits_errors_and_signals_through_cleanup(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        assert lib.run_recorder(lambda session: 0) == 0
        assert lib.run_recorder(lambda session: 5) == 5

        def stop(session: object) -> int:
            raise lib.DemoExit(9)

        def broken(session: object) -> int:
            raise OSError(28, "No space left on device", "demo/.x")

        def interrupted(session: object) -> int:
            os.kill(os.getpid(), signal.SIGTERM)
            return 0

        assert lib.run_recorder(stop) == 9
        assert lib.run_recorder(broken) == 1
        assert "No space left on device" in output_of(capfd)
        assert lib.run_recorder(interrupted) == 143


class TestRemainingBranches:
    def test_a_second_lock_in_the_same_process_is_refused_and_leaves_no_owner(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        repo = lock_repo(tmp_path)
        holder = lib.LegacyRecordingLock()
        assert holder.acquire(repo) == 0
        rival = lib.LegacyRecordingLock()
        assert rival.acquire(repo) == 1
        assert f"Another legacy demo recorder holds {holder.lock_file}." in output_of(capfd)
        assert (rival.lock_file, rival.owner_file) == ("", "")
        assert owner_files(repo) == [Path(holder.owner_file)]
        assert holder.release() == 0

    def test_release_tolerates_an_owner_file_that_is_already_gone(self, tmp_path: Path) -> None:
        repo = lock_repo(tmp_path)
        lock = lib.LegacyRecordingLock()
        assert lock.acquire(repo) == 0
        os.unlink(lock.owner_file)
        assert lock.release() == 0
        assert (lock.lock_file, lock.owner_file) == ("", "")

    def test_overlapping_matches_redact_the_one_that_starts_first(self, tmp_path: Path) -> None:
        cast = write_cast(tmp_path / "c.cast", [0.1, "o", "AKIA123456789012FAKE"])
        lib.sanitize_cast(cast)
        assert rendered(cast) == "REDACTED_AWS_ACCESS_KEY_ID"

    def test_publish_pair_without_a_gif_prints_only_the_cast(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        pair = Pair(tmp_path, new_gif=False)
        lib.publish_pair(
            lib.RecordingSession(),
            str(pair.stage / "demo.cast"),
            "",
            str(pair.final / "demo.cast"),
            str(pair.final / "demo.gif"),
        )
        text = output_of(capfd)
        assert "✓ Recording pair published" in text
        assert "GIF published" not in text
        assert pair.finals() == ("new cast", None)
