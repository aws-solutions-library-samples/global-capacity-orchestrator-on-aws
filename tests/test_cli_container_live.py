"""`.github/scripts/cli_container_live.py`: the live proof of the generated `gco` function.

The proof runs here against a fixture checkout (`GCO_CLI_CONTAINER_LIVE_REPO_ROOT`)
holding the real `scripts/install-cli-container.sh`, with a scripted `docker` on
PATH that answers `info`, `build`, `image inspect` and `run` the way a runtime
would. The real setup script installs the function and real `bash` sources it,
so only the runtime behind them is faked. Covered: the whole proof (one build,
the function installed, `gco --version` and `gco dag validate` answered
through it with the fixture mounted at /workspace, the socket proof's
detection, build and image check, the `--no-socket` proof, and the DAG fixture
and proof image removed afterwards); `--skip-build` and both `--image` forms;
`--expect-socket` accepting the chosen socket and refusing another; each
preflight, setup and proof failure; the retries with a growing delay; the
`--no-runtime` refusal and the two ways a setup script can fail it; and the
argument errors. The live proofs that build the real gco-dev image with docker,
finch and podman run in integration-tests.yml.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests._ci_scripts import REPO_ROOT, load_ci_script

live = load_ci_script("cli_container_live")

SETUP = REPO_ROOT / "scripts" / "install-cli-container.sh"

#: The scripted runtime. It logs every invocation to $RT_CALLS and is steered
#: through the environment:
#:   FAKE_RT_INFO / FAKE_RT_INSPECT     exit status of `info` / `image inspect`
#:   FAKE_RT_BUILD_FAILURES             how many `build` calls fail first
#:   FAKE_RT_VERSION_REPLY              what `gco --version` prints ("fail": exit 125)
#:   FAKE_RT_VALIDATE_REPLY             what `gco dag validate` prints
#:   FAKE_RT_SOCKET                     "none": every socket probe fails
#:   FAKE_RT_DETECT_REPLY               the detection's reply with the socket
#:   FAKE_RT_DETECT_NO_SOCKET_REPLY     the same without it
#:   FAKE_RT_PROOF_BUILD_FAILURES       how many builds through the socket fail first
#:   FAKE_RT_PROOF_INSPECT              exit status of inspecting the proof image
FAKE_RUNTIME = r"""
import os
import sys

arguments = sys.argv[1:]
line = " ".join(arguments)
with open(os.environ["RT_CALLS"], "a", encoding="utf-8") as calls:
    calls.write(line + "\n")
with open(os.environ["RT_CALLS"], encoding="utf-8") as calls:
    logged = calls.read().splitlines()


def status(variable):
    sys.exit(int(os.environ.get(variable, "0")))


def failures(variable):
    return int(os.environ.get(variable, "0"))


def reply(variable, default):
    value = os.environ.get(variable, default)
    if value == "fail":
        sys.stderr.write("fake docker: cannot start container\n")
        sys.exit(125)
    print(value)


verb = arguments[0] if arguments else ""
if verb == "info":
    status("FAKE_RT_INFO")
elif verb == "--version":
    print("Docker version 28.0.0, build fake")
elif verb == "image":
    if line.startswith("image inspect gco-cli-container-live-build:"):
        status("FAKE_RT_PROOF_INSPECT")
    if not line.startswith("image rm "):
        status("FAKE_RT_INSPECT")
elif verb == "build":
    if sum(call.startswith("build ") for call in logged) <= failures("FAKE_RT_BUILD_FAILURES"):
        sys.stderr.write("fake docker: build failed (registry timeout)\n")
        sys.exit(1)
elif verb == "run":
    if "target=/var/run/docker.sock" in line and " sh -c " in line:
        if os.environ.get("FAKE_RT_SOCKET") == "none":
            sys.exit(3)
        print("server=Docker/28.0.0\ngco-socket-ok")
    elif " python -c " in line and ":/var/run/docker.sock " in line:
        reply("FAKE_RT_DETECT_REPLY", "docker")
    elif " python -c " in line:
        reply(
            "FAKE_RT_DETECT_NO_SOCKET_REPLY",
            "None\nNo container runtime is reachable from the CLI container: "
            "the gco function mounted no runtime socket",
        )
    elif " docker build " in line:
        builds = sum(" docker build " in call for call in logged)
        if builds <= failures("FAKE_RT_PROOF_BUILD_FAILURES"):
            sys.stderr.write("fake docker: failed to resolve source metadata (i/o timeout)\n")
            sys.exit(1)
        # Keep the Dockerfile the build was given; the proof removes its own.
        with open(arguments[arguments.index("-f") + 1], encoding="utf-8") as dockerfile:
            built = dockerfile.read()
        with open(os.environ["RT_CALLS"] + ".dockerfile", "w", encoding="utf-8") as kept:
            kept.write(built)
    elif line.endswith(" gco --version"):
        reply("FAKE_RT_VERSION_REPLY", "gco 7.6.4")
    elif " gco dag validate " in line:
        reply("FAKE_RT_VALIDATE_REPLY", "DAG cli-container-live-probe is valid")
"""

DEFAULT_SOCKET_SUMMARY = (
    "Socket mount      : /var/run/docker.sock -> /var/run/docker.sock (BuildKit)"
)


def write_program(path: Path, source: str) -> None:
    """An executable Python program; -S skips site-packages, which these never need."""
    path.write_text(f"#!{sys.executable} -S\n{source}", encoding="utf-8")
    path.chmod(0o755)


@dataclass
class Fixture:
    checkout: Path
    bin_dir: Path
    home: Path
    calls_file: Path
    sleeps: list[float]

    @property
    def setup(self) -> Path:
        return self.checkout / "scripts" / "install-cli-container.sh"

    def calls(self) -> list[str]:
        return self.calls_file.read_text(encoding="utf-8").splitlines()

    def replace_setup(self, source: str) -> None:
        """Put a scripted setup script where the real one was linked."""
        self.setup.unlink()
        write_program(self.setup, source)


@pytest.fixture
def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fixture:
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    (checkout / "scripts" / "install-cli-container.sh").symlink_to(SETUP)
    # The setup script checks that the Dockerfile it builds exists, and the
    # generated function starts a container only in a GCO checkout's root:
    # cdk.json beside app.py and the gco package.
    (checkout / "Dockerfile.cli").write_text("FROM scratch\n", encoding="utf-8")
    (checkout / "gco").mkdir()
    for name in ("cdk.json", "app.py", "gco/__init__.py"):
        (checkout / name).touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_program(bin_dir / "docker", FAKE_RUNTIME)
    home = tmp_path / "home"
    home.mkdir()
    calls_file = tmp_path / "runtime-calls"
    calls_file.touch()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RT_CALLS", str(calls_file))
    monkeypatch.setenv("GCO_CLI_CONTAINER_LIVE_REPO_ROOT", str(checkout))
    monkeypatch.setenv("GCO_DEV_IMAGE_BUILD_RETRY_DELAY", "0")
    for variable in ("DOCKER_HOST", "GCO_CONTAINER_RUNTIME", "CDK_DOCKER", "XDG_RUNTIME_DIR"):
        monkeypatch.delenv(variable, raising=False)
    sleeps: list[float] = []
    monkeypatch.setattr(live.time, "sleep", sleeps.append)
    return Fixture(checkout, bin_dir, home, calls_file, sleeps)


def prove(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], *argv: str, **steer: str
) -> tuple[int, str]:
    """Run the proof with the fake runtime steered by ``steer``; its exit status and output."""
    for variable, value in steer.items():
        monkeypatch.setenv(variable, value)
    status = live.main(list(argv))
    captured = capfd.readouterr()
    return status, captured.out + captured.err


class TestTheWholeProof:
    def test_it_builds_installs_and_proves_everything_through_the_function(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(monkeypatch, capfd, "docker")
        assert status == 0, output
        for expected in (
            "=== preflight: docker ===",
            "Docker version 28.0.0",
            "install-cli-container.sh builds gco-dev from Dockerfile.cli with docker",
            "gco --version -> gco 7.6.4",
            "DAG cli-container-live-probe is valid",
            DEFAULT_SOCKET_SUMMARY,
            "detect_container_runtime() in the container -> docker",
            "  | No container runtime is reachable from the CLI container",
            "ALL CHECKS PASSED for docker",
        ):
            assert expected in output
        assert re.search(
            r"docker image inspect gco-cli-container-live-build:\d+ -> present in the runtime store",
            output,
        )
        calls = fixture.calls()
        # One image build, of gco-dev; the function then ran the CLI from the
        # fixture root with the DAG path forwarded as given.
        assert sum(call.startswith("build ") for call in calls) == 1
        assert any("-t gco-dev" in call for call in calls)
        assert any(
            re.fullmatch(
                rf"run .* -v {re.escape(str(fixture.checkout))}:/workspace .* gco --version", call
            )
            for call in calls
        )
        assert any(
            re.fullmatch(
                r"run .* gco dag validate \.gco_cli_container_live\.\d+/ci-dag\.yaml", call
            )
            for call in calls
        )
        # The socket proof built with CDK's platform in the function's own
        # container and removed its image; the --no-socket function ran
        # without the socket mount.
        assert any(
            re.search(
                r"^run .* -v /var/run/docker.sock:/var/run/docker.sock .* docker build "
                r"--platform linux/amd64 -t gco-cli-container-live-build:\d+ ",
                call,
            )
            for call in calls
        )
        assert any(call.startswith("image rm gco-cli-container-live-build:") for call in calls)
        detections = [call for call in calls if " python -c " in call]
        assert len(detections) == 2
        assert sum("docker.sock" in call for call in detections) == 1
        # The DAG fixture left the checkout, and ~/.aws exists for the mount.
        assert not list(fixture.checkout.glob(".gco_cli_container_live.*"))
        assert (fixture.home / ".aws").is_dir()
        assert fixture.sleeps == []

    def test_skip_build_reuses_the_image_and_tells_the_setup_script_not_to_build(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", "--image", "my-dev:latest"
        )
        assert status == 0, output
        assert (
            "using existing image: my-dev:latest (--skip-build); install-cli-container.sh --no-build"
            in output
        )
        calls = fixture.calls()
        assert "image inspect my-dev:latest" in calls
        assert not any(call.startswith("build ") for call in calls)
        assert any(re.fullmatch(r"run .* my-dev:latest gco --version", call) for call in calls)

    def test_the_image_option_takes_its_value_after_an_equals_sign_too(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(monkeypatch, capfd, "--image=other-dev", "docker", "--skip-build")
        assert status == 0, output
        assert "image inspect other-dev" in fixture.calls()

    def test_expect_socket_accepts_the_socket_discovery_chose(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", "--expect-socket", "/var/run/docker.sock"
        )
        assert status == 0, output
        assert "ALL CHECKS PASSED for docker" in output

    def test_expect_socket_refuses_any_other_socket(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch,
            capfd,
            "docker",
            "--skip-build",
            "--expect-socket=/run/user/1000/docker.sock",
        )
        assert status == 1
        assert (
            "FAIL: expected the function to share /run/user/1000/docker.sock "
            f"({DEFAULT_SOCKET_SUMMARY})" in output
        )


class TestPreflightAndSetup:
    def test_skip_build_fails_when_the_image_is_not_present(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(monkeypatch, capfd, "docker", "--skip-build", FAKE_RT_INSPECT="1")
        assert status == 1
        assert "FAIL: --skip-build set but image 'gco-dev' was not found in docker" in output

    def test_a_runtime_that_is_not_on_path_fails_preflight(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        (fixture.bin_dir / "docker").unlink()
        monkeypatch.setenv("PATH", str(fixture.bin_dir))
        status, output = prove(monkeypatch, capfd, "docker")
        assert status == 1
        assert "FAIL: docker is not on PATH" in output

    def test_a_runtime_whose_daemon_does_not_answer_fails_preflight(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(monkeypatch, capfd, "docker", FAKE_RT_INFO="1")
        assert status == 1
        assert "FAIL: docker is installed but 'docker info' does not answer" in output
        assert not any(call.startswith("build ") for call in fixture.calls())

    def test_a_missing_setup_script_is_reported_before_anything_runs(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fixture.setup.unlink()
        status, output = prove(monkeypatch, capfd, "docker")
        assert status == 1
        assert f"FAIL: setup script not found or not executable: {fixture.setup}" in output
        assert fixture.calls() == []

    def test_a_setup_run_that_fails_once_is_retried_after_a_wait(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        # The setup script tries its build three times itself, so three failed
        # builds are one failed setup run; the fourth build succeeds.
        status, output = prove(monkeypatch, capfd, "docker", FAKE_RT_BUILD_FAILURES="3")
        assert status == 0, output
        assert "install-cli-container.sh failed (attempt 1/3); retrying in 15s" in output
        assert "install-cli-container.sh failed (attempt 2/3)" not in output
        assert sum(call.startswith("build ") for call in fixture.calls()) == 4
        assert fixture.sleeps == [15]

    def test_a_setup_run_that_keeps_failing_stops_after_three_attempts(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(monkeypatch, capfd, "docker", FAKE_RT_BUILD_FAILURES="99")
        assert status == 1
        assert "retrying in 15s" in output
        assert "retrying in 30s" in output
        assert (
            "FAIL: install-cli-container.sh failed to build gco-dev / install the gco function "
            "for docker (after 3 attempts)" in output
        )
        assert "ALL CHECKS PASSED" not in output
        assert fixture.sleeps == [15, 30]

    def test_skip_build_fails_when_the_setup_script_cannot_install_the_function(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        # The setup script refuses an image name it cannot write into a profile
        # safely; the fake runtime "finds" any image, so the refusal is the
        # setup script's own.
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", "--image", "gco-dev\nrm -rf ~"
        )
        assert status == 1
        assert (
            "FAIL: install-cli-container.sh failed to install the gco function for docker" in output
        )

    def test_a_setup_script_that_writes_no_function_block_is_caught(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fixture.replace_setup("")
        status, output = prove(monkeypatch, capfd, "docker", "--skip-build")
        assert status == 1
        assert "FAIL: setup script did not write a gco function block" in output


class TestTheCliProofs:
    def test_a_cli_that_fails_through_the_function_is_reported_with_its_output(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(monkeypatch, capfd, "docker", FAKE_RT_VERSION_REPLY="fail")
        assert status == 1
        assert "  | fake docker: cannot start container" in output
        assert "FAIL: 'gco --version' failed through the generated function" in output

    def test_a_cli_that_prints_nothing_through_the_function_is_reported(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(monkeypatch, capfd, "docker", FAKE_RT_VERSION_REPLY="")
        assert status == 1
        assert "FAIL: 'gco --version' produced no output" in output

    def test_a_dag_validation_that_fails_through_the_function_is_reported(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(monkeypatch, capfd, "docker", FAKE_RT_VALIDATE_REPLY="fail")
        assert status == 1
        assert "gco --version -> gco 7.6.4" in output
        assert re.search(
            r"FAIL: 'gco dag validate \.gco_cli_container_live\.\d+/ci-dag\.yaml' failed through "
            "the generated function",
            output,
        )

    def test_a_dag_validation_that_does_not_say_the_dag_is_valid_fails(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch,
            capfd,
            "docker",
            FAKE_RT_VALIDATE_REPLY="manifest not found: probe-job.yaml",
        )
        assert status == 1
        assert "  | manifest not found: probe-job.yaml" in output
        assert (
            "FAIL: expected 'is valid' (workspace bind mount or cwd not wired correctly)" in output
        )


class TestTheSocketProof:
    def test_a_function_that_shares_no_socket_fails_with_the_setup_summary(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(monkeypatch, capfd, "docker", "--skip-build", FAKE_RT_SOCKET="none")
        assert status == 1
        assert (
            "FAIL: the generated function shares no runtime socket with the container (Socket "
            "mount      : none (no Docker-compatible API answered at /var/run/docker.sock))"
        ) in output

    def test_a_function_whose_run_line_does_not_end_in_gco_args_cannot_become_a_runner(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fixture.replace_setup(
            "import sys\n"
            "arguments = sys.argv[1:]\n"
            "rc = arguments[arguments.index('--rc') + 1]\n"
            "with open(rc, 'w') as block:\n"
            "    block.write('# >>> gco >>>\\ngco() {\\n'\n"
            "        '    docker run --rm -v /var/run/docker.sock:/var/run/docker.sock'\n"
            '        \' -v "$PWD:/workspace" -w /workspace gco-dev gco "${@}"\\n}\\n\'\n'
            "        '# <<< gco <<<\\n')\n"
            "print('  Socket mount      : /var/run/docker.sock -> /var/run/docker.sock (BuildKit)')\n"
        )
        status, output = prove(monkeypatch, capfd, "docker", "--skip-build")
        assert status == 1
        assert "DAG cli-container-live-probe is valid" in output
        assert "  | gco() {" in output
        assert "FAIL: could not derive a command runner from the generated function" in output

    def test_runtime_detection_that_cannot_run_in_the_container_is_reported(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", FAKE_RT_DETECT_REPLY="fail"
        )
        assert status == 1
        assert "  | fake docker: cannot start container" in output
        assert "FAIL: the CLI's runtime detection could not run in the CLI container" in output

    def test_runtime_detection_that_finds_nothing_through_the_socket_fails(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", FAKE_RT_DETECT_REPLY="None"
        )
        assert status == 1
        assert "detect_container_runtime() in the container -> None" in output
        assert "FAIL: the CLI found no container runtime through the shared socket" in output

    def test_a_dockerfile_without_a_from_line_leaves_nothing_to_build_on(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        (fixture.checkout / "Dockerfile.cli").write_text("# no base image\n", encoding="utf-8")
        status, output = prove(monkeypatch, capfd, "docker", "--skip-build")
        assert status == 1
        dockerfile = fixture.checkout / "Dockerfile.cli"
        assert f"FAIL: no FROM line in {dockerfile} to build the proof image on" in output

    def test_the_proof_image_builds_on_the_cli_images_base(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        (fixture.checkout / "Dockerfile.cli").write_text(
            "# the first FROM is the base\nFROM python:3.14-slim@sha256:abc AS base\nFROM base\n",
            encoding="utf-8",
        )
        status, output = prove(monkeypatch, capfd, "docker", "--skip-build")
        assert status == 0, output
        built = Path(f"{fixture.calls_file}.dockerfile").read_text(encoding="utf-8")
        assert built == live.BUILD_PROOF_DOCKERFILE.format(base="python:3.14-slim@sha256:abc")
        assert "RUN --mount=type=cache" in built

    def test_a_build_through_the_socket_that_fails_once_is_retried(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", FAKE_RT_PROOF_BUILD_FAILURES="1"
        )
        assert status == 0, output
        assert "  | fake docker: failed to resolve source metadata (i/o timeout)" in output
        assert "the build through the socket failed (attempt 1/3); retrying in 15s" in output
        assert "ALL CHECKS PASSED for docker" in output
        assert fixture.sleeps == [15]

    def test_a_build_through_the_socket_that_keeps_failing_stops_after_three_attempts(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", FAKE_RT_PROOF_BUILD_FAILURES="99"
        )
        assert status == 1
        assert "retrying in 30s" in output
        assert "FAIL: 'docker build' through the shared socket failed (after 3 attempts)" in output
        # The image tag was chosen, so the cleanup still tries to remove it.
        assert any(
            call.startswith("image rm gco-cli-container-live-build:") for call in fixture.calls()
        )

    def test_an_image_the_host_runtime_cannot_see_fails_the_proof(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", FAKE_RT_PROOF_INSPECT="1"
        )
        assert status == 1
        assert (
            "FAIL: the image built through the socket is not in docker's image store, so CDK "
            "could not push it" in output
        )


def wrap_setup_for_no_socket(fixture: Fixture, behaviour: str) -> None:
    """Run the real setup script, except that its --no-socket run fails or ignores the flag."""
    fixture.replace_setup(
        "import os\n"
        "import sys\n"
        "arguments = []\n"
        "for argument in sys.argv[1:]:\n"
        "    if argument == '--no-socket':\n"
        f"        if {behaviour!r} == 'fail':\n"
        "            sys.stderr.write('fake setup: refused\\n')\n"
        "            sys.exit(1)\n"
        "        continue\n"
        "    arguments.append(argument)\n"
        f"os.execvp('bash', ['bash', {str(SETUP)!r}, *arguments])\n"
    )


class TestTheNoSocketProof:
    def test_a_no_socket_install_that_fails_is_reported(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        wrap_setup_for_no_socket(fixture, "fail")
        status, output = prove(monkeypatch, capfd, "docker", "--skip-build")
        assert status == 1
        assert (
            "FAIL: install-cli-container.sh --no-socket failed to install the gco function for "
            "docker" in output
        )

    def test_a_no_socket_function_that_still_shares_the_socket_fails(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        wrap_setup_for_no_socket(fixture, "ignore")
        status, output = prove(monkeypatch, capfd, "docker", "--skip-build")
        assert status == 1
        assert "FAIL: the --no-socket function still shares a runtime socket" in output

    def test_runtime_detection_that_cannot_run_without_the_socket_is_reported(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", FAKE_RT_DETECT_NO_SOCKET_REPLY="fail"
        )
        assert status == 1
        assert (
            "FAIL: the CLI's runtime detection could not run in the --no-socket CLI container"
            in output
        )

    def test_a_runtime_found_without_the_socket_fails(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", FAKE_RT_DETECT_NO_SOCKET_REPLY="docker"
        )
        assert status == 1
        assert (
            "FAIL: the CLI found a container runtime although the function shares no socket"
            in output
        )

    def test_the_proof_needs_the_clis_advice_for_the_cli_container(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status, output = prove(
            monkeypatch, capfd, "docker", "--skip-build", FAKE_RT_DETECT_NO_SOCKET_REPLY="None"
        )
        assert status == 1
        assert "FAIL: expected the CLI container's 'no runtime' advice from the CLI" in output


class TestTheNoRuntimeRefusal:
    def test_the_real_setup_script_refuses_and_writes_no_function(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        # The fake docker on PATH answers; the proof's own stubs must mask it.
        status, output = prove(monkeypatch, capfd, "--no-runtime")
        assert status == 0, output
        assert "no container runtime" in output
        assert "PASS: script refused with guidance and wrote no gco function." in output
        assert fixture.calls() == []

    def test_a_setup_script_that_succeeds_fails_the_proof(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fixture.replace_setup("print('installed')\n")
        status, output = prove(monkeypatch, capfd, "--no-runtime")
        assert status == 1
        assert "FAIL: expected a non-zero exit when no runtime answers (got 0)" in output

    def test_a_refusal_without_the_guidance_fails_the_proof(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        fixture.replace_setup(
            "import sys\nsys.stderr.write('something else went wrong\\n')\nsys.exit(1)\n"
        )
        status, output = prove(monkeypatch, capfd, "--no-runtime")
        assert status == 1
        assert "  | something else went wrong" in output
        assert "FAIL: expected 'no container runtime' guidance in the output" in output

    def test_a_refusal_that_still_writes_the_function_fails_the_proof(
        self, fixture: Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        # Honour --rc <file> the way the real script does, then misbehave:
        # refuse with the right words but leave a function block behind.
        fixture.replace_setup(
            "import sys\n"
            "arguments = sys.argv[1:]\n"
            "with open(arguments[arguments.index('--rc') + 1], 'w') as rc:\n"
            "    rc.write('# >>> gco >>>\\ngco() { :; }\\n# <<< gco <<<\\n')\n"
            "sys.stderr.write('error: no container runtime found\\n')\n"
            "sys.exit(1)\n"
        )
        status, output = prove(monkeypatch, capfd, "--no-runtime")
        assert status == 1
        assert (
            "FAIL: rc must not contain a gco function block when no runtime is available" in output
        )


class TestArguments:
    def test_help_prints_the_module_documentation(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as stopped:
            live.main(["--help"])
        assert stopped.value.code == 0
        help_text = capsys.readouterr().out
        assert "cli_container_live.py" in help_text
        assert "gco dag validate" in help_text

    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param(["--bogus"], id="unknown-option"),
            pytest.param([], id="no-runtime-and-no-no-runtime"),
            pytest.param(["docker", "--no-runtime"], id="both-a-runtime-and-no-runtime"),
            pytest.param(["lxc"], id="unknown-runtime"),
            pytest.param(["docker", "--image"], id="image-without-a-value"),
            pytest.param(["docker", "--expect-socket"], id="expect-socket-without-a-value"),
        ],
    )
    def test_bad_arguments_exit_2_with_the_usage(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as stopped:
            live.main(argv)
        assert stopped.value.code == 2
        assert "usage: cli_container_live.py" in capsys.readouterr().err


class TestHelpers:
    def test_a_runner_needs_the_function_to_start_with_its_name(self, tmp_path: Path) -> None:
        rc = tmp_path / "rc"
        rc.write_text('# >>> gco >>>\n    docker run --rm gco-dev gco "$@"\n', encoding="utf-8")
        runner = tmp_path / "runner"
        live.write_command_runner(rc, runner)
        assert runner.read_text(encoding="utf-8") == ""

    def test_a_runner_drops_gco_from_every_run_line_of_the_function_only(
        self, tmp_path: Path
    ) -> None:
        rc = tmp_path / "rc"
        rc.write_text(
            'other() {\n    x gco "$@"\n}\n'
            'gco() {\n    if [ -t 0 ]; then\n        a gco "$@"\n    else\n        b gco "$@"\n'
            '    fi\n}\nafter gco "$@"\n',
            encoding="utf-8",
        )
        runner = tmp_path / "runner"
        live.write_command_runner(rc, runner)
        assert runner.read_text(encoding="utf-8") == (
            'gco_dev_run() {\n    if [ -t 0 ]; then\n        a "$@"\n    else\n        b "$@"\n'
            "    fi\n}\n"
        )

    def test_a_missing_dockerfile_has_no_base_image(self, tmp_path: Path) -> None:
        assert live.base_image(tmp_path / "Dockerfile.cli") == ""

    def test_the_repository_root_is_the_scripts_checkout_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GCO_CLI_CONTAINER_LIVE_REPO_ROOT", raising=False)
        assert live.repo_root() == REPO_ROOT
