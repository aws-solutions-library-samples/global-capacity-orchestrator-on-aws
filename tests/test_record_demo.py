"""`demo/record_demo.py`, the guarded recorder of the live demo, run in place against a fixture checkout with a private kubeconfig.

``main()`` runs in process with GCO_RECORDING_REPO_ROOT at a disposable Git
repository that links the real demo/lib_demo.py and demo/live_demo.py and
carries a fake ``cli`` package, a cdk.json and a previous cast/GIF pair. aws,
kubectl, asciinema and agg are faked on an isolated PATH; asciinema really
runs the recorder's wrapper, so the real live demo runs inside the recording
as a child process (through the recorder's ``gco`` shim, against the faked
cluster, with ``time.sleep`` disabled through a test-only sitecustomize).
Covered: a guarded recording that publishes a sanitized pair and removes the
private kubeconfig, with every recorded kubectl, aws and CLI call bound to
that kubeconfig; SKIP_GIF and the cast-only fallback without agg; offline
re-rendering without any AWS, Kubernetes or asciinema call; the agg and
SKIP_SANITIZE refusals; a lock another recorder holds; a failed render that
keeps the previous pair; every preflight failure in one pass; a missing demo
script; GCO_DEMO_ENABLE validated in preflight and exported to the recorded
demo; the kubectl context checks (wrong context, unreachable cluster, a
snapshot that fails, is empty, drifts or cannot reach the cluster, and a
region override that stays bound when the context drifts before the demo's
namespace-wide cleanup); and each cleanup failure (credential file, rollback,
lock) turning the run into a failure.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests._demo_scripts import (
    DEMO_DIR,
    FAKE_AGG,
    FAKE_ASCIINEMA,
    FAKE_RECORDING_AWS,
    FAKE_RECORDING_KUBECTL,
    REPO_ROOT,
    demo_results_lock,
    fake_cli_package,
    git_commit_all,
    isolated_path,
    load_demo_script,
    no_sleep_site,
    write_program,
)

lib = load_demo_script("lib_demo")
recorder = load_demo_script("record_demo")

CLEARED = (
    "DEMO_COLS",
    "DEMO_ROWS",
    "DEMO_SPEED",
    "DEMO_THEME",
    "SKIP_GIF",
    "SKIP_SANITIZE",
    "RENDER_EXISTING",
    "GCO_DEMO_ENABLE",
    "GCO_DEMO_REGION",
    "GCO_DEMO_NONINTERACTIVE",
    "GCO_DEMO_FAST",
    "GCO_DEMO_GUARDED_RECORDING",
    "COLUMNS",
)
FORBIDDEN = "import os, sys\nopen(os.environ['FORBIDDEN_MARKER'], 'a').write(' '.join(sys.argv) + '\\n')\nsys.exit(97)\n"
CDK_JSON = (
    '{"context":{"project_name":"gco","deployment_regions":{"regional":["us-east-1"]},'
    '"eks_cluster":{"endpoint_access":"PUBLIC"}}}\n'
)


@dataclass
class LiveRecording:
    root: Path
    checkout: Path
    fakes: Path
    operator_kubeconfig: Path
    monkeypatch: pytest.MonkeyPatch
    capfd: pytest.CaptureFixture[str]

    @property
    def cast(self) -> Path:
        return self.checkout / "demo" / "live_demo.cast"

    @property
    def gif(self) -> Path:
        return self.checkout / "demo" / "live_demo.gif"

    def staging(self) -> list[Path]:
        return sorted((self.checkout / "demo").glob(".live-demo-recording.*"))

    def lock(self) -> Path:
        return self.checkout / ".git" / "gco-legacy-recording.lock"

    def log(self, name: str) -> list[str]:
        path = self.root / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def started(self) -> bool:
        return (self.root / "asciinema-started").exists()

    def run(self, **steer: str) -> tuple[int, str]:
        for name, value in steer.items():
            self.monkeypatch.setenv(name, value)
        self.capfd.readouterr()
        status = recorder.main()
        captured = self.capfd.readouterr()
        return status, captured.out + captured.err


@pytest.fixture
def live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> LiveRecording:
    checkout = tmp_path / "checkout"
    (checkout / "demo").mkdir(parents=True)
    for script in ("lib_demo.py", "live_demo.py"):
        (checkout / "demo" / script).symlink_to(DEMO_DIR / script)
    (checkout / "cdk.json").write_text(CDK_JSON, encoding="utf-8")
    (checkout / "demo" / "live_demo.cast").write_text(
        '{"version":2,"width":116,"height":36}\n[0.1,"o","previous demo"]\n', encoding="utf-8"
    )
    (checkout / "demo" / "live_demo.gif").write_text("previous gif\n", encoding="utf-8")
    fake_cli_package(checkout)
    sha = git_commit_all(checkout)
    fakes = tmp_path / "fakes"
    for name, source in (
        ("asciinema", FAKE_ASCIINEMA),
        ("agg", FAKE_AGG),
        ("aws", FAKE_RECORDING_AWS),
        ("kubectl", FAKE_RECORDING_KUBECTL),
        ("clear", ""),
    ):
        write_program(fakes / name, source)
    for name in CLEARED:
        monkeypatch.delenv(name, raising=False)
    operator_kubeconfig = tmp_path / "operator-kubeconfig"
    operator_kubeconfig.write_text("operator-kubeconfig-sentinel\n", encoding="utf-8")
    site = no_sleep_site(tmp_path / "site")
    for name, value in {
        "PATH": isolated_path(fakes, tmp_path / "tools"),
        "PYTHONPATH": f"{site}{os.pathsep}{REPO_ROOT}",
        "TERM": "xterm",
        "KUBECONFIG": str(operator_kubeconfig),
        "GCO_RECORDING_REPO_ROOT": str(checkout),
        "GCO_RECORDING_LIVE": "1",
        "GCO_EXPECTED_GIT_SHA": sha,
        "GCO_EXPECTED_ACCOUNT_ID": "123456789012",
        "ASCIINEMA_ARGV": str(tmp_path / "asciinema-argv"),
        "ASCIINEMA_MARKER": str(tmp_path / "asciinema-started"),
        "ASCIINEMA_KUBECONFIG": str(tmp_path / "asciinema-kubeconfig"),
        "AWS_CALLS": str(tmp_path / "aws-calls"),
        "KUBECTL_CALLS": str(tmp_path / "kubectl-calls"),
        "CLI_CALLS": str(tmp_path / "cli-calls"),
        "FORBIDDEN_MARKER": str(tmp_path / "forbidden"),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(lib, "STYLE", lib.Style())
    return LiveRecording(tmp_path, checkout, fakes, operator_kubeconfig, monkeypatch, capfd)


@pytest.fixture
def results() -> object:
    """The live demo inside the recording downloads into the fixed results path."""
    with demo_results_lock() as directory:
        yield directory


def forbid(live: LiveRecording, *tools: str) -> None:
    for tool in tools:
        write_program(live.fakes / tool, FORBIDDEN)


class TestGuardedLiveRecording:
    def test_a_guarded_recording_publishes_a_sanitized_pair_and_removes_the_private_kubeconfig(
        self, live: LiveRecording, results: object
    ) -> None:
        status, output = live.run()
        assert status == 0, output
        assert live.started()
        for expected in (
            "=== GCO Live Demo Recorder ===",
            "✓ agg installed (agg 1.5.0)",
            "✓ asciinema installed (asciinema 2.4.0)",
            "✓ live_demo.py found",
            "✓ lib_demo.py found",
            "✓ kubectl installed",
            "✓ kubectl context matches the authorized GCO EKS cluster",
            "✓ kubectl connected to cluster",
            "✓ Private kubeconfig snapshot verified; operator kubeconfig remains untouched",
            "Recording live demo (116x36)...",
            "✓ Raw recording complete; sanitizing before publication",
            "✓ Cast sanitized and independently verified",
            "✓ Unsupported glyphs normalized for agg",
            "Converting to GIF (speed=3x, theme=monokai)...",
            f"✓ Recording pair published: {live.cast}",
            f"✓ GIF published: {live.gif}",
            "Embed in README: ![GCO Live Demo](demo/live_demo.gif)",
        ):
            assert expected in output, expected
        cast = live.cast.read_text(encoding="utf-8")
        assert "000000000000" in cast
        assert "REDACTED_AWS_ACCESS_KEY_ID" in cast
        assert "123456789012" not in cast
        assert "\u2713" in cast
        assert live.gif.read_text(encoding="utf-8") == "rendered gif\n"
        # The recorded demo ran against the isolated kubeconfig, never the operator's.
        kubectl = live.log("kubectl-calls")
        assert any(
            "/.live-demo-recording." in call and call.endswith("|get nodes --request-timeout=5s")
            for call in kubectl
        )
        assert not any(
            call.startswith(f"{live.operator_kubeconfig}|delete jobs") for call in kubectl
        )
        demo_cli = [call for call in live.log("cli-calls") if "stacks\x1flist" in call]
        assert demo_cli and all("/.live-demo-recording." in call.split("|")[0] for call in demo_cli)
        assert any("files\x1fdownload" in call for call in live.log("cli-calls"))
        [kubeconfig, mode] = live.log("asciinema-kubeconfig")
        assert kubeconfig.endswith("/kubeconfig") and "/.live-demo-recording." in kubeconfig
        assert mode == "0o600"
        assert not Path(kubeconfig).exists()
        assert (
            live.operator_kubeconfig.read_text(encoding="utf-8") == "operator-kubeconfig-sentinel\n"
        )
        assert live.staging() == []
        assert not live.lock().exists()
        argv = live.log("asciinema-argv")
        assert argv[:8] == [
            "rec",
            "--return",
            "--cols",
            "116",
            "--rows",
            "36",
            "--overwrite",
            "--command",
        ]

    def test_skip_gif_publishes_the_cast_alone_and_removes_the_stale_gif(
        self, live: LiveRecording, results: object
    ) -> None:
        status, output = live.run(SKIP_GIF="1")
        assert status == 0, output
        assert "Recording pair published" in output
        assert "GIF published" not in output
        assert not live.gif.exists()
        assert "000000000000" in live.cast.read_text(encoding="utf-8")

    def test_without_agg_a_live_recording_warns_and_falls_back_to_the_cast(
        self, live: LiveRecording, results: object
    ) -> None:
        (live.fakes / "agg").unlink()
        status, output = live.run()
        assert status == 0, output
        assert (
            "! agg not installed — will produce .cast only\n    brew install agg (macOS) or cargo install agg"
            in output
        )
        assert "1 warnings" in output
        assert not live.gif.exists()

    def test_a_valid_override_is_confirmed_and_reaches_the_recorded_demo(
        self, live: LiveRecording, results: object
    ) -> None:
        status, output = live.run(GCO_DEMO_ENABLE="valkey")
        assert status == 0, output
        assert "✓ Run-scoped enablement overrides valid (valkey)" in output
        submits = [call for call in live.log("cli-calls") if "submit-direct" in call]
        assert any("examples/valkey-cache-job.yaml" in call for call in submits)
        assert not any("examples/fsx-lustre-job.yaml" in call for call in submits)

    def test_an_unknown_override_is_refused_before_anything_is_recorded(
        self, live: LiveRecording
    ) -> None:
        status, output = live.run(GCO_DEMO_ENABLE="valkeyy")
        assert status == 1
        assert "✗ GCO_DEMO_ENABLE names an unknown feature or chart" in output
        assert not live.started()


class TestOfflineAndPreflight:
    def test_render_existing_makes_no_aws_kubernetes_or_asciinema_call(
        self, live: LiveRecording
    ) -> None:
        forbid(live, "aws", "kubectl", "asciinema")
        live.cast.write_text(
            '{"version":2,"width":120,"height":37}\n[0.1,"o","verified existing cast"]\n',
            encoding="utf-8",
        )
        status, output = live.run(RENDER_EXISTING="1")
        assert status == 0, output
        assert "Re-rendering verified live-demo cast (116x36, speed=3x)..." in output
        assert "verified existing cast" in live.cast.read_text(encoding="utf-8")
        assert live.gif.read_text(encoding="utf-8") == "rendered gif\n"
        assert not (live.root / "forbidden").exists()
        assert live.staging() == []

    def test_render_existing_without_agg_fails_and_keeps_the_pair(
        self, live: LiveRecording
    ) -> None:
        (live.fakes / "agg").unlink()
        status, output = live.run(RENDER_EXISTING="1")
        assert status == 1
        assert "✗ agg is required for RENDER_EXISTING=1" in output
        assert "Install agg; the existing live-demo GIF will be preserved" in output
        assert live.gif.read_text(encoding="utf-8") == "previous gif\n"
        assert live.staging() == []

    def test_a_lock_held_by_another_recorder_refuses_and_leaves_that_lock_alone(
        self, live: LiveRecording
    ) -> None:
        live.lock().write_text("pid=1\nrepo=another-worktree\n", encoding="utf-8")
        status, output = live.run(RENDER_EXISTING="1")
        assert status == 1
        assert "Another legacy demo recorder holds " in output
        assert "/gco-legacy-recording.lock." in output
        assert live.lock().read_text(encoding="utf-8") == "pid=1\nrepo=another-worktree\n"
        assert sorted(live.lock().parent.glob("gco-legacy-recording.lock.owner.*")) == []
        assert live.gif.read_text(encoding="utf-8") == "previous gif\n"
        assert live.staging() == []

    def test_a_failed_render_returns_agg_status_and_keeps_the_previous_pair(
        self, live: LiveRecording
    ) -> None:
        write_program(
            live.fakes / "agg",
            'import sys\nif sys.argv[1:2] == ["--version"]:\n    print("agg 1.5.0")\n'
            "    sys.exit(0)\nsys.exit(3)\n",
        )
        status, output = live.run(RENDER_EXISTING="1")
        assert status == 3
        assert "Converting to GIF (speed=3x, theme=" in output
        assert "Recording pair published" not in output
        assert "previous demo" in live.cast.read_text(encoding="utf-8")
        assert live.gif.read_text(encoding="utf-8") == "previous gif\n"
        assert live.staging() == []
        assert not live.lock().exists()

    def test_skip_sanitize_fails_before_touching_the_pair(self, live: LiveRecording) -> None:
        forbid(live, "agg")
        status, output = live.run(RENDER_EXISTING="1", SKIP_SANITIZE="1")
        assert status == 1
        assert "SKIP_SANITIZE is not allowed for publishable recordings" in output
        assert live.gif.read_text(encoding="utf-8") == "previous gif\n"

    def test_render_existing_must_be_0_or_1_and_needs_a_cast(self, live: LiveRecording) -> None:
        status, output = live.run(RENDER_EXISTING="2")
        assert status == 1
        assert "RENDER_EXISTING must be 0 or 1" in output
        live.cast.unlink()
        status, output = live.run(RENDER_EXISTING="1")
        assert status == 1
        assert "Existing live-demo cast not found" in output
        assert live.gif.read_text(encoding="utf-8") == "previous gif\n"

    def test_low_disk_space_is_a_warning_not_a_refusal(self, live: LiveRecording) -> None:
        live.monkeypatch.setattr(lib, "available_megabytes", lambda path: 42)
        status, output = live.run(RENDER_EXISTING="1")
        assert status == 0, output
        assert "! Low disk space: 42 MB\n    Free up space before rendering" in output

    def test_preflight_lists_every_missing_prerequisite_and_records_nothing(
        self, live: LiveRecording
    ) -> None:
        for tool in ("asciinema", "kubectl"):
            (live.fakes / tool).unlink()
        (live.checkout / "cdk.json").unlink()
        live.monkeypatch.setattr(lib.sys, "executable", "")
        for name in ("GCO_RECORDING_LIVE", "GCO_EXPECTED_GIT_SHA", "GCO_EXPECTED_ACCOUNT_ID"):
            live.monkeypatch.delenv(name)
        status, output = live.run(GCO_DEMO_ENABLE="valkey")
        assert status == 1
        for expected in (
            "✗ asciinema not installed",
            "✗ cdk.json not found",
            "✗ Cannot validate GCO_DEMO_ENABLE",
            "✗ kubectl not installed",
            "✗ Repository GCO CLI module is not importable",
            "✗ Live recording authorization failed",
            "Fix the issues above before recording.",
        ):
            assert expected in output, expected
        assert not live.started()
        assert not live.lock().exists()
        assert live.staging() == []

    def test_preflight_fails_when_a_demo_script_is_missing(self, live: LiveRecording) -> None:
        (live.checkout / "demo" / "live_demo.py").unlink()
        status, output = live.run()
        assert status == 1
        assert "✗ live_demo.py not found\n    Fix: Restore demo/live_demo.py" in output
        assert "✓ lib_demo.py found" in output
        assert not live.started()

    def test_a_wrong_kubectl_context_fails_before_asciinema_starts(
        self, live: LiveRecording
    ) -> None:
        write_program(
            live.fakes / "kubectl",
            "import sys\nif sys.argv[1:3] == ['config', 'view']:\n    print('https://wrong.eks.example')\n    sys.exit(0)\nsys.exit(97)\n",
        )
        status, output = live.run()
        assert status == 1
        assert (
            "✗ kubectl context does not match the authorized cluster\n    Fix: Select gco-us-east-1 before recording"
            in output
        )
        assert not live.started()
        assert live.staging() == []

    def test_an_unreachable_cluster_fails_preflight_after_the_context_matched(
        self, live: LiveRecording
    ) -> None:
        status, output = live.run(FAKE_NODES="fail")
        assert status == 1
        assert "✓ kubectl context matches the authorized GCO EKS cluster" in output
        assert "✗ kubectl cannot reach the cluster" in output
        assert "Fix: Run gco stacks access -r us-east-1 before recording" in output
        assert not live.started()


class TestPrivateKubeconfig:
    @pytest.mark.parametrize(
        ("snapshot", "message"),
        [
            ("fail", "Unable to snapshot the authorized kubectl context for recording."),
            ("empty", "The authorized kubectl context snapshot is empty."),
        ],
    )
    def test_a_failed_or_empty_snapshot_stops_the_recording_before_asciinema(
        self, snapshot: str, message: str, live: LiveRecording
    ) -> None:
        status, output = live.run(FAKE_KUBECONFIG_SNAPSHOT=snapshot)
        assert status == 1
        assert message in output
        assert not live.started()
        assert live.staging() == []
        assert not live.lock().exists()

    def test_the_isolated_kubeconfig_must_still_point_at_the_authorized_cluster(
        self, live: LiveRecording
    ) -> None:
        status, output = live.run(FAKE_ISOLATED_CONTEXT="drifts")
        assert status == 1
        assert "The isolated kubeconfig does not match the authorized cluster." in output
        assert not live.started()
        kubectl = live.log("kubectl-calls")
        # The operator's context passed; only the isolated copy was re-checked.
        assert any(
            call.startswith(f"{live.operator_kubeconfig}|config view --minify") for call in kubectl
        )
        assert any(
            call.split("|")[0].endswith("/kubeconfig") and "|config view --minify" in call
            for call in kubectl
        )

    def test_the_isolated_kubeconfig_must_reach_the_cluster(self, live: LiveRecording) -> None:
        status, output = live.run(FAKE_ISOLATED_NODES="fail")
        assert status == 1
        assert "The isolated kubeconfig cannot reach the authorized cluster." in output
        assert not live.started()

    def test_a_region_override_stays_bound_when_the_context_drifts_before_the_demo_cleanup(
        self, live: LiveRecording, results: object
    ) -> None:
        (live.checkout / "cdk.json").write_text(
            '{"context":{"project_name":"research","deployment_regions":{"regional":["us-east-1"]},'
            '"eks_cluster":{"endpoint_access":"PUBLIC"}}}\n',
            encoding="utf-8",
        )
        import subprocess

        subprocess.run(
            [
                "git",
                "-C",
                str(live.checkout),
                "-c",
                "user.name=CI",
                "-c",
                "user.email=ci@example.invalid",
                "commit",
                "-qam",
                "research",
            ],
            check=True,
        )
        sha = subprocess.run(
            ["git", "-C", str(live.checkout), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        status, output = live.run(
            GCO_EXPECTED_GIT_SHA=sha,
            GCO_DEMO_REGION="ap-southeast-1",
            FAKE_CONTEXT_DRIFT_AFTER="2",
            FAKE_ASCIINEMA_SHOW="1",
        )
        assert status != 0
        assert live.started()
        assert "Active kubectl context does not match the authorized GCO EKS cluster." in output
        [kubeconfig, mode] = live.log("asciinema-kubeconfig")
        assert mode == "0o600"
        assert not Path(kubeconfig).exists()
        assert (
            live.operator_kubeconfig.read_text(encoding="utf-8") == "operator-kubeconfig-sentinel\n"
        )
        kubectl = live.log("kubectl-calls")
        assert sum("|config view --minify" in call for call in kubectl) == 3
        aws = live.log("aws-calls")
        describe = "|eks describe-cluster --name research-ap-southeast-1 --region ap-southeast-1 "
        assert sum(describe in call for call in aws) == 3
        assert sum(call.startswith(f"{kubeconfig}{describe}") for call in aws) == 2
        assert not any("research-us-east-1" in call for call in aws)
        assert any(call.startswith(f"{kubeconfig}|version --client") for call in kubectl)
        assert any(
            call.startswith(f"{kubeconfig}|") and "stacks\x1flist" in call
            for call in live.log("cli-calls")
        )
        # The demo stopped before its namespace-wide cleanup.
        assert not any("|delete jobs --all" in call for call in kubectl)
        assert live.staging() == []


class TestCleanupFailures:
    def test_a_kubeconfig_the_cleanup_cannot_remove_turns_success_into_failure(
        self, live: LiveRecording, results: object
    ) -> None:
        real_unlink = os.unlink

        def unlink(path: object, *args: object, **kwargs: object) -> None:
            text = str(path)
            if text == "kubeconfig" or (
                text.endswith("/kubeconfig") and "/.live-demo-recording." in text
            ):
                raise PermissionError(1, "Operation not permitted", text)
            real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

        live.monkeypatch.setattr(lib.os, "unlink", unlink)
        status, output = live.run()
        assert status == 1
        assert "✓ Recording pair published" in output
        assert "Unable to remove the staged credential-bearing kubeconfig." in output
        [staging] = live.staging()
        assert (staging / "kubeconfig").exists()
        assert not live.lock().exists()

    def test_a_rollback_that_cannot_restore_the_pair_preserves_staging_and_releases_the_lock(
        self, live: LiveRecording, results: object
    ) -> None:
        real_replace, real_copy2 = os.replace, lib.shutil.copy2

        def replace(source: str, destination: str) -> None:
            if str(destination).endswith("/demo/live_demo.gif"):
                raise OSError(5, "Input/output error", str(destination))
            real_replace(source, destination)

        def copy2(source: str, destination: str, **kwargs: object) -> object:
            if str(destination).endswith(".restore-cast"):
                raise OSError(5, "Input/output error", str(destination))
            return real_copy2(source, destination, **kwargs)

        live.monkeypatch.setattr(lib.os, "replace", replace)
        live.monkeypatch.setattr(lib.shutil, "copy2", copy2)
        status, output = live.run()
        assert status == 1
        assert "Recording publication failed and rollback could not complete." in output
        assert (
            f"Recording publication rollback failed; preserving staging at {live.checkout}/demo/.live-demo-recording."
            in output
        )
        assert live.staging()
        assert not live.lock().exists()

    def test_a_recording_lock_that_cannot_be_released_is_reported(
        self, live: LiveRecording, results: object
    ) -> None:
        real_unlink = os.unlink

        def unlink(path: object, *args: object, **kwargs: object) -> None:
            if str(path).endswith("/gco-legacy-recording.lock"):
                raise PermissionError(1, "Operation not permitted", str(path))
            real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

        live.monkeypatch.setattr(lib.os, "unlink", unlink)
        status, output = live.run()
        assert status == 1
        assert "Recording pair published" in output
        assert "Unable to release legacy recording lock" in output


def test_the_recorder_is_an_executable_python_program_whose_shim_runs_this_interpreter() -> None:
    script = DEMO_DIR / "record_demo.py"
    assert os.access(script, os.X_OK)
    assert script.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")
    assert recorder.gco_shim("/opt/py thon/bin/python3") == (
        "#!/bin/sh\nexec '/opt/py thon/bin/python3' -m cli.main \"$@\"\n"
    )
