"""`demo/record_deploy.py` and `demo/record_destroy.py`, the guarded recorders of a deploy and a teardown, run in place against a fixture checkout.

Both recorders run ``lib_demo.record_stack``, so every test runs once for each.
``main()`` runs in process with GCO_RECORDING_REPO_ROOT at a disposable Git
repository that carries a fake ``cli`` package (the repository CLI the recorded
command runs), a cdk.json and a previous cast/GIF pair, and with asciinema,
agg and aws faked on an isolated PATH: asciinema really runs the recorder's
wrapper through sh and then writes a cast carrying an account ID, an
access-key ID and a glyph agg cannot render. Covered: a guarded recording that
publishes a sanitized, verified, normalized pair (the exact asciinema and agg
argv, the recorded argv and working directory, staging and lock gone),
GCO_DEMO_ENABLE reaching the command as one ``--enable`` value or not at all,
an unknown name refused before anything runs, the recorded command's status
propagated with the previous pair intact, offline re-rendering without AWS or
asciinema, the agg and SKIP_SANITIZE refusals, a cast-only fallback without
agg, every preflight failure in one pass, a held lock, low disk space, a failed
render, a signal mid-recording, and each cleanup failure (rollback, staging,
lock) turning the run into a failure.
"""

from __future__ import annotations

import os
import signal
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest

from tests._demo_scripts import (
    DEMO_DIR,
    FAKE_AGG,
    FAKE_ASCIINEMA,
    FAKE_RECORDING_AWS,
    REPO_ROOT,
    fake_cli_package,
    git_commit_all,
    isolated_path,
    load_demo_script,
    no_sleep_site,
    write_program,
)

lib = load_demo_script("lib_demo")
RECORDERS = {
    "deploy": load_demo_script("record_deploy"),
    "destroy": load_demo_script("record_destroy"),
}
DEFAULTS = {"deploy": ("140", "37", "15"), "destroy": ("116", "36", "50")}
CLEARED = (
    "DEMO_COLS",
    "DEMO_ROWS",
    "DEMO_SPEED",
    "DEMO_THEME",
    "DEMO_FONT_FAMILY",
    "SKIP_GIF",
    "SKIP_SANITIZE",
    "SKIP_EMOJI_STRIP",
    "RENDER_EXISTING",
    "GCO_DEMO_ENABLE",
    "FAKE_CLI_STATUS",
)
FORBIDDEN = "import os, sys\nopen(os.environ['FORBIDDEN_MARKER'], 'a').write(' '.join(sys.argv) + '\\n')\nsys.exit(97)\n"


@dataclass
class Recording:
    verb: str
    module: ModuleType
    root: Path
    checkout: Path
    fakes: Path
    sha: str
    monkeypatch: pytest.MonkeyPatch
    capfd: pytest.CaptureFixture[str]

    @property
    def cast(self) -> Path:
        return self.checkout / "demo" / f"{self.verb}.cast"

    @property
    def gif(self) -> Path:
        return self.checkout / "demo" / f"{self.verb}.gif"

    def staging(self) -> list[Path]:
        return sorted((self.checkout / "demo").glob(f".{self.verb}-recording.*"))

    def lock(self) -> Path:
        return self.checkout / ".git" / "gco-legacy-recording.lock"

    def log(self, name: str) -> str:
        path = self.root / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def cli_calls(self) -> list[list[str]]:
        return [line.split("|", 2) for line in self.log("cli-calls").splitlines()]

    def run(self, **steer: str) -> tuple[int, str]:
        for name, value in steer.items():
            self.monkeypatch.setenv(name, value)
        self.capfd.readouterr()
        status = self.module.main()
        captured = self.capfd.readouterr()
        return status, captured.out + captured.err


@pytest.fixture(params=sorted(RECORDERS))
def recording(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> Recording:
    verb = request.param
    # A path with a space and a literal `$`: nothing may be quoted into a shell.
    checkout = tmp_path / f"{verb} recorder; literal $checkout"
    (checkout / "demo").mkdir(parents=True)
    (checkout / "cdk.json").write_text('{"context":{"project_name":"gco"}}\n', encoding="utf-8")
    (checkout / "demo" / f"{verb}.cast").write_text(
        '{"version":2,"width":140,"height":37}\n[0.1,"o","previous recording"]\n', encoding="utf-8"
    )
    (checkout / "demo" / f"{verb}.gif").write_text("previous gif\n", encoding="utf-8")
    fake_cli_package(checkout)
    sha = git_commit_all(checkout)
    fakes = tmp_path / "fakes"
    write_program(fakes / "asciinema", FAKE_ASCIINEMA)
    write_program(fakes / "agg", FAKE_AGG)
    write_program(fakes / "aws", FAKE_RECORDING_AWS)
    for name in CLEARED:
        monkeypatch.delenv(name, raising=False)
    site = no_sleep_site(tmp_path / "site")
    for name, value in {
        "PATH": isolated_path(fakes, tmp_path / "tools"),
        "PYTHONPATH": f"{site}{os.pathsep}{REPO_ROOT}",
        "TERM": "xterm",
        "GCO_RECORDING_REPO_ROOT": str(checkout),
        "GCO_RECORDING_LIVE": "1",
        "GCO_EXPECTED_GIT_SHA": sha,
        "GCO_EXPECTED_ACCOUNT_ID": "123456789012",
        "ASCIINEMA_ARGV": str(tmp_path / "asciinema-argv"),
        "ASCIINEMA_MARKER": str(tmp_path / "asciinema-started"),
        "AWS_CALLS": str(tmp_path / "aws-calls"),
        "CLI_CALLS": str(tmp_path / "cli-calls"),
        "FORBIDDEN_MARKER": str(tmp_path / "forbidden"),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(lib, "STYLE", lib.Style())
    return Recording(verb, RECORDERS[verb], tmp_path, checkout, fakes, sha, monkeypatch, capfd)


def forbid(recording: Recording, *tools: str) -> None:
    for tool in tools:
        write_program(recording.fakes / tool, FORBIDDEN)


class TestGuardedRecording:
    def test_a_guarded_recording_publishes_a_sanitized_verified_pair(
        self, recording: Recording
    ) -> None:
        status, output = recording.run()
        assert status == 0, output
        verb, (cols, rows, speed) = recording.verb, DEFAULTS[recording.verb]
        for expected in (
            f"=== GCO {verb.title()} Recorder ===",
            "✓ agg installed",
            "✓ asciinema installed",
            "✓ Repository GCO CLI module importable",
            "✓ No run-scoped overrides (cdk.json defaults apply)",
            "✓ Live consent, Git SHA, and AWS account guards verified",
            f"Recording {verb} ({cols}x{rows})...",
            f"This will run python3 -m cli.main stacks {verb}-all -y\n",
            "✓ Raw recording complete; sanitizing before publication",
            "✓ Cast sanitized and verified (AWS account/access-key IDs redacted)",
            "✓ Tofu-triggering codepoints stripped (ℹ→i, ✅→✓, ✨→*, 📦→[pkg], 🚀→>>)",
            f"Converting to GIF (speed={speed}x, theme=monokai)...",
            f"✓ Recording pair published: {recording.cast}",
            f"✓ GIF published: {recording.gif}",
            f"To replay:       asciinema play {recording.cast}",
            f"  ![GCO {verb.title()}](demo/{verb}.gif)",
        ):
            assert expected in output, expected
        cast = recording.cast.read_text(encoding="utf-8")
        assert "000000000000" in cast
        assert "REDACTED_AWS_ACCESS_KEY_ID" in cast
        assert "123456789012" not in cast
        assert "\u2713 done" in cast
        assert recording.gif.read_text(encoding="utf-8") == "rendered gif\n"
        assert recording.staging() == []
        assert not recording.lock().exists()
        argv = recording.log("asciinema-argv").splitlines()
        assert argv[:8] == [
            "rec",
            "--return",
            "--cols",
            cols,
            "--rows",
            rows,
            "--overwrite",
            "--command",
        ]
        assert argv[8].endswith(' "$GCO_RECORDING_WRAPPER"')
        assert argv[9].startswith(f"{recording.checkout}/demo/.{verb}-recording.")
        assert argv[9].endswith(f"/{verb}.cast")
        # The recorded command ran this checkout's CLI, from the checkout.
        [(_, cwd, args)] = recording.cli_calls()[-1:]
        assert cwd == str(recording.checkout)
        assert args.split("\x1f") == ["stacks", f"{verb}-all", "-y"]

    def test_gco_demo_enable_reaches_the_recorded_command_as_one_enable_value(
        self, recording: Recording
    ) -> None:
        names = "fsx_lustre,valkey,aurora_pgvector,vector_store,slurm,yunikorn"
        status, output = recording.run(GCO_DEMO_ENABLE=names, SKIP_GIF="1")
        assert status == 0, output
        assert (
            f"This will run python3 -m cli.main stacks {recording.verb}-all -y --enable {names}"
            in output
        )
        assert f"✓ Run-scoped enablement overrides valid ({names})" in output
        assert recording.cli_calls()[-1][2].split("\x1f") == [
            "stacks",
            f"{recording.verb}-all",
            "-y",
            "--enable",
            names,
        ]

    def test_an_unknown_override_name_is_refused_before_anything_runs(
        self, recording: Recording
    ) -> None:
        status, output = recording.run(GCO_DEMO_ENABLE="fsx_lustre,slurmm")
        assert status == 1
        assert "✗ GCO_DEMO_ENABLE names an unknown feature or chart" in output
        assert f"gco stacks {recording.verb}-all --help" in output
        assert not Path(os.environ["ASCIINEMA_MARKER"]).exists()
        assert not recording.lock().exists()

    def test_a_failed_recorded_command_keeps_the_previous_pair(self, recording: Recording) -> None:
        status, output = recording.run(FAKE_CLI_STATUS="42", SKIP_GIF="1")
        assert status == 42, output
        assert "Raw recording complete" not in output
        assert "previous recording" in recording.cast.read_text(encoding="utf-8")
        assert recording.gif.read_text(encoding="utf-8") == "previous gif\n"
        assert recording.staging() == []
        assert not recording.lock().exists()

    def test_custom_dimensions_speed_and_theme_reach_asciinema_and_agg(
        self, recording: Recording
    ) -> None:
        write_program(
            recording.fakes / "agg",
            "import os, sys\nopen(os.environ['AGG_ARGV'], 'w').write('\\n'.join(sys.argv[1:]))\nopen(sys.argv[-1], 'w').write('gif')\n",
        )
        recording.monkeypatch.setenv("AGG_ARGV", str(recording.root / "agg-argv"))
        status, output = recording.run(
            DEMO_COLS="90", DEMO_ROWS="24", DEMO_SPEED="2", DEMO_THEME="dracula"
        )
        assert status == 0, output
        assert recording.log("asciinema-argv").splitlines()[2:6] == ["--cols", "90", "--rows", "24"]
        agg = recording.log("agg-argv").splitlines()
        assert agg[:4] == ["--speed", "2", "--theme", "dracula"]
        assert agg[-4:-2] == ["--rows", "24"]
        assert agg[-2].endswith(f"/{recording.verb}.cast") and "-recording." in agg[-2]


class TestOfflineAndRefusals:
    def test_render_existing_makes_no_aws_or_asciinema_call(self, recording: Recording) -> None:
        forbid(recording, "aws", "asciinema")
        before = recording.cast.read_text(encoding="utf-8")
        status, output = recording.run(RENDER_EXISTING="1")
        assert status == 0, output
        assert f"✓ Existing {recording.verb} cast found for offline rendering" in output
        verb, (cols, rows, speed) = recording.verb, DEFAULTS[recording.verb]
        assert f"Re-rendering verified {verb} cast ({cols}x{rows}, speed={speed}x)..." in output
        assert recording.cast.read_text(encoding="utf-8") == before
        assert recording.gif.read_text(encoding="utf-8") == "rendered gif\n"
        assert not (recording.root / "forbidden").exists()
        assert recording.staging() == []

    def test_render_existing_without_agg_fails_and_keeps_the_pair(
        self, recording: Recording
    ) -> None:
        (recording.fakes / "agg").unlink()
        status, output = recording.run(RENDER_EXISTING="1")
        assert status == 1
        assert "✗ agg is required for RENDER_EXISTING=1" in output
        assert f"Install agg; the existing {recording.verb} GIF will be preserved" in output
        assert recording.gif.read_text(encoding="utf-8") == "previous gif\n"
        assert recording.staging() == []

    def test_skip_sanitize_is_refused_before_touching_artifacts(self, recording: Recording) -> None:
        forbid(recording, "agg")
        status, output = recording.run(RENDER_EXISTING="1", SKIP_SANITIZE="1")
        assert status == 1
        assert "SKIP_SANITIZE is not allowed for publishable recordings" in output
        assert recording.gif.read_text(encoding="utf-8") == "previous gif\n"
        assert recording.staging() == []

    def test_render_existing_must_be_0_or_1(self, recording: Recording) -> None:
        status, output = recording.run(RENDER_EXISTING="2")
        assert status == 1
        assert "RENDER_EXISTING must be 0 or 1" in output
        assert not Path(os.environ["ASCIINEMA_MARKER"]).exists()

    def test_render_existing_refuses_when_there_is_no_cast(self, recording: Recording) -> None:
        recording.cast.unlink()
        status, output = recording.run(RENDER_EXISTING="1")
        assert status == 1
        assert f"Existing {recording.verb} cast not found" in output
        assert recording.gif.read_text(encoding="utf-8") == "previous gif\n"

    def test_low_disk_space_is_a_warning_not_a_refusal(self, recording: Recording) -> None:
        recording.monkeypatch.setattr(lib, "available_megabytes", lambda path: 42)
        status, output = recording.run(RENDER_EXISTING="1")
        assert status == 0, output
        assert "! Low disk space: 42 MB\n    Free up space" in output
        assert recording.gif.read_text(encoding="utf-8") == "rendered gif\n"

    def test_without_agg_a_live_recording_warns_and_publishes_the_cast_alone(
        self, recording: Recording
    ) -> None:
        (recording.fakes / "agg").unlink()
        status, output = recording.run()
        assert status == 0, output
        assert "! agg not installed — will produce .cast only\n    brew install agg" in output
        assert "1 warnings" in output
        assert "GIF published" not in output
        assert not recording.gif.exists()
        assert "000000000000" in recording.cast.read_text(encoding="utf-8")

    def test_preflight_lists_every_missing_prerequisite_and_records_nothing(
        self, recording: Recording
    ) -> None:
        (recording.fakes / "asciinema").unlink()
        (recording.checkout / "cdk.json").unlink()
        recording.monkeypatch.setattr(lib.sys, "executable", "")
        for name in ("GCO_RECORDING_LIVE", "GCO_EXPECTED_GIT_SHA", "GCO_EXPECTED_ACCOUNT_ID"):
            recording.monkeypatch.delenv(name)
        status, output = recording.run(GCO_DEMO_ENABLE="valkey")
        assert status == 1
        for expected in (
            "✗ asciinema not installed",
            "✗ Repository GCO CLI module is not importable",
            "✗ cdk.json not found",
            "✗ Cannot validate GCO_DEMO_ENABLE",
            "✗ Live recording authorization failed",
            "Results:  2 passed  5 failed  0 warnings",
            "Fix the issues above before recording.",
        ):
            assert expected in output, expected
        assert not Path(os.environ["ASCIINEMA_MARKER"]).exists()
        assert not recording.lock().exists()
        assert recording.staging() == []

    def test_a_recording_lock_held_by_another_recorder_stops_the_run(
        self, recording: Recording
    ) -> None:
        holder = lib.LegacyRecordingLock()
        assert holder.acquire(recording.checkout) == 0
        try:
            status, output = recording.run(RENDER_EXISTING="1")
        finally:
            holder.release()
        assert status == 1
        assert "Another legacy demo recorder holds" in output
        assert recording.staging() == []

    def test_a_missing_checkout_is_named(self, recording: Recording, tmp_path: Path) -> None:
        status, output = recording.run(GCO_RECORDING_REPO_ROOT=str(tmp_path / "nowhere"))
        assert status == 1
        assert "The checkout to record does not exist" in output


def failing_after(
    real: Callable[..., object], match: Callable[[str], bool]
) -> Callable[..., object]:
    def wrapper(source: str, destination: str, *args: object, **kwargs: object) -> object:
        if match(str(destination)):
            raise OSError(5, "Input/output error", str(destination))
        return real(source, destination, *args, **kwargs)

    return wrapper


class TestFailuresAfterRecording:
    def test_a_failed_render_keeps_the_previous_pair(self, recording: Recording) -> None:
        write_program(recording.fakes / "agg", "import sys\nsys.exit(3)\n")
        status, output = recording.run()
        assert status == 3, output
        assert "previous recording" in recording.cast.read_text(encoding="utf-8")
        assert recording.gif.read_text(encoding="utf-8") == "previous gif\n"
        assert recording.staging() == []

    def test_a_signal_mid_recording_rolls_back_and_releases_the_lock(
        self, recording: Recording
    ) -> None:
        write_program(
            recording.fakes / "asciinema",
            "import os, signal\nos.kill(os.getppid(), signal.SIGTERM)\n",
        )
        status, output = recording.run()
        assert status == 143, output
        assert "previous recording" in recording.cast.read_text(encoding="utf-8")
        assert recording.staging() == []
        assert not recording.lock().exists()
        assert signal.getsignal(signal.SIGTERM) is not signal.SIG_IGN

    def test_a_rollback_that_cannot_restore_the_pair_preserves_staging_and_releases_the_lock(
        self, recording: Recording
    ) -> None:
        recording.monkeypatch.setattr(
            lib.os,
            "replace",
            failing_after(os.replace, lambda d: d.endswith(f"/demo/{recording.verb}.gif")),
        )
        recording.monkeypatch.setattr(
            lib.shutil,
            "copy2",
            failing_after(lib.shutil.copy2, lambda d: d.endswith(".restore-cast")),
        )
        status, output = recording.run()
        assert status == 1
        assert "Recording publication failed and rollback could not complete." in output
        assert (
            f"Recording publication rollback failed; preserving staging at {recording.checkout}/demo/.{recording.verb}-recording."
            in output
        )
        assert recording.staging()
        assert not recording.lock().exists()

    def test_a_staging_directory_the_cleanup_cannot_remove_fails_the_run_after_publication(
        self, recording: Recording
    ) -> None:
        real_rmdir = os.rmdir

        def rmdir(path: object, *args: object, **kwargs: object) -> None:
            if f"/.{recording.verb}-recording." in str(path):
                raise OSError(66, "Directory not empty", str(path))
            real_rmdir(path, *args, **kwargs)  # type: ignore[arg-type]

        recording.monkeypatch.setattr(lib.os, "rmdir", rmdir)
        status, output = recording.run()
        assert status == 1
        assert "✓ Recording pair published" in output
        assert recording.staging()
        assert not recording.lock().exists()

    def test_a_lock_that_cannot_be_released_is_reported(self, recording: Recording) -> None:
        real_unlink = os.unlink

        def unlink(path: object, *args: object, **kwargs: object) -> None:
            if str(path).endswith("/gco-legacy-recording.lock"):
                raise PermissionError(1, "Operation not permitted", str(path))
            real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

        recording.monkeypatch.setattr(lib.os, "unlink", unlink)
        status, output = recording.run()
        assert status == 1
        assert "✓ Recording pair published" in output
        assert "Unable to release legacy recording lock" in output


def test_both_recorders_are_executable_python_programs() -> None:
    for name in ("record_deploy.py", "record_destroy.py"):
        script = DEMO_DIR / name
        assert os.access(script, os.X_OK)
        assert script.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")
    assert sys.executable
