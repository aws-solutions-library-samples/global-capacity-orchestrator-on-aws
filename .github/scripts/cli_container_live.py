#!/usr/bin/env python3
"""Live proof that scripts/install-cli-container.sh generates a working ``gco`` shell function.

``tests/BATS/test_install_cli_container.bats`` fakes the container runtimes and
only inspects the text the setup script writes. This script closes that gap
end to end against a real runtime and the real ``gco-dev`` image: it runs
``scripts/install-cli-container.sh`` to build the image and install the
generated function into a throwaway rc file, sources that file in a fresh
``bash``, and proves through the function:

* ``gco --version``: the real CLI runs, and the argument reaches it.
* ``gco dag validate <relative path>``: an offline command that reads files
  from the mounted workspace through a relative path, which proves argument
  forwarding, the ``$PWD`` -> ``/workspace`` bind mount and
  ``cwd=/workspace`` at once.
* The runtime socket: the function shares the runtime's Docker-compatible API
  socket. In a container started the way the function starts it, the CLI's
  own runtime detection finds a daemon, and a ``docker build`` with CDK's
  ``--platform`` and a ``RUN --mount`` leaves its image in the runtime's own
  store, which is where CDK pushes images from.
* ``--no-socket``: a function installed without the socket finds no runtime,
  and the CLI says how the CLI container gets one.

``Dockerfile.cli`` installs the CLI editable (``pip install -e .``) at
``/workspace``, so the generated function runs only from the project
directory: it mounts ``$PWD`` at ``/workspace``, and ``gco`` resolves its
source there. The proof therefore runs from the repository root and writes its
DAG fixture into a throwaway subdirectory of it.

``--no-runtime`` proves the refusal instead: with every runtime masked by a
stub that fails ``<runtime> info``, the setup script must exit non-zero with
guidance and write no function.

Usage::

    python3 .github/scripts/cli_container_live.py <docker|finch|podman> \\
      [--skip-build] [--image NAME] [--expect-socket PATH]
    python3 .github/scripts/cli_container_live.py --no-runtime

``--expect-socket PATH`` additionally requires the function to share exactly
that socket, so a CI job pins which candidate socket discovery chose.
``--skip-build`` reuses an existing image and tells the setup script not to
build one.

On Linux, finch talks to a root-owned daemon, so the finch CI job runs this
script with sudo; docker (the docker group) and podman (rootless) run it as
the normal user. The script itself never calls sudo.

``GCO_CLI_CONTAINER_LIVE_REPO_ROOT`` points the proof at another checkout:
tests/test_cli_container_live.py runs it against a fixture checkout with a
faked runtime, so the proof never writes its DAG fixture into a real one.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess  # nosec B404 - fixed argv, never a shell string
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

RUNTIMES = ("docker", "finch", "podman")
#: The setup script opens the function block in the rc file with this.
BLOCK_MARKER = ">>> gco >>>"
#: The function shares a runtime socket by mounting it here in the container.
SOCKET_TARGET = ":/var/run/docker.sock"
#: How the function's run lines end: the image runs gco with the arguments.
RUN_LINE_END = ' gco "$@"'
#: Tries of each step that pulls from a registry. The first wait is
#: FIRST_RETRY_DELAY seconds and each later one doubles.
ATTEMPTS = 3
FIRST_RETRY_DELAY = 15
#: Sources the file named by $1, then runs the function named by $0 with the
#: remaining arguments, so no path or argument is quoted into a script.
SOURCE_AND_CALL = '. "$1"; shift; "$0" "$@"'
#: Runs in the CLI container: what the CLI's runtime detection finds, and the
#: advice it gives when it finds nothing.
DETECT_PY = (
    "from cli._container_runtime import container_runtime_error_message as message, "
    "detect_container_runtime as detect; runtime = detect(); print(runtime); "
    'print("" if runtime else message())'
)
NO_RUNTIME_ADVICE = "No container runtime is reachable from the CLI container"
#: The image the socket proof builds: CDK's --platform, a RUN --mount cache
#: (a BuildKit feature) and a COPY from the build context.
BUILD_PROOF_DOCKERFILE = (
    "FROM {base}\n"
    "RUN --mount=type=cache,target=/var/cache/gco-proof echo cached > /var/cache/gco-proof/marker"
    " && cat /var/cache/gco-proof/marker\n"
    "COPY probe-job.yaml /probe-job.yaml\n"
)


class ProofFailed(Exception):
    """The proof failed; the message says how."""


def say(text: str) -> None:
    print(text, flush=True)


def note(title: str) -> None:
    say(f"\n=== {title} ===")


def show(text: str) -> None:
    """Echo captured output, indented so it reads apart from the proof's own lines."""
    for line in text.rstrip("\n").split("\n") if text.strip() else []:
        say(f"  | {line}")


def text_of(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def run(*command: str | Path, **options: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosec B603 - fixed argv, never a shell string
        [str(part) for part in command], text=True, errors="replace", check=False, **options
    )


def quietly(*command: str | Path) -> bool:
    """Whether ``command`` succeeds, with its output discarded."""
    return run(*command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def tee(command: Sequence[str | Path], log: Path) -> bool:
    """Run ``command`` with its stdout both on ours and in ``log``; whether it succeeded."""
    with (
        log.open("w", encoding="utf-8") as sink,
        subprocess.Popen(  # nosec B603 - fixed argv, never a shell string
            [str(part) for part in command], stdout=subprocess.PIPE, text=True, errors="replace"
        ) as process,
    ):
        assert process.stdout is not None
        for line in process.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            sink.write(line)
    return process.returncode == 0


def retried(attempt: Callable[[], bool], failure: str, cause: str) -> bool:
    """Run ``attempt`` up to ATTEMPTS times, waiting longer after each failure."""
    delay = FIRST_RETRY_DELAY
    for number in range(1, ATTEMPTS + 1):
        if attempt():
            return True
        if number < ATTEMPTS:
            print(
                f"{failure} (attempt {number}/{ATTEMPTS}); retrying in {delay}s "
                f"(usually a transient {cause})",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)
            delay *= 2
    return False


def base_image(dockerfile: Path) -> str:
    """The image of the first ``FROM`` line, or "" when there is none."""
    for line in text_of(dockerfile).splitlines():
        if match := re.search(r"^FROM ([^ ]*)", line):
            return match.group(1)
    return ""


def write_command_runner(rc: Path, runner: Path) -> None:
    """Write the rc file's ``gco`` function as ``gco_dev_run``.

    ``gco_dev_run`` is the function with the trailing ``gco`` dropped from its
    run lines, so it runs any command in a container started exactly the way
    the function starts one.
    """
    lines = text_of(rc).splitlines()
    if not any(line.endswith(RUN_LINE_END) for line in lines):
        show(text_of(rc))
        raise ProofFailed("could not derive a command runner from the generated function")
    function: list[str] = []
    for line in lines:
        if not function and line.startswith("gco() {"):
            function.append("gco_dev_run() {" + line.removeprefix("gco() {"))
        elif function:
            if line.endswith(RUN_LINE_END):
                function.append(line.removesuffix(RUN_LINE_END) + ' "$@"')
            else:
                function.append(line)
            if line.startswith("}"):
                break
    runner.write_text("".join(f"{line}\n" for line in function), encoding="utf-8")


class Proof:
    """One run of the proof against one checkout and runtime."""

    def __init__(self, root: Path, runtime: str, image: str, work: Path) -> None:
        self.root = root
        self.setup = root / "scripts" / "install-cli-container.sh"
        self.runtime = runtime
        self.image = image
        self.work = work
        self.fixture = ""  # the DAG fixture's directory, relative to the root
        self.build_tag = ""  # the image the socket proof builds; removed at the end

    def call(
        self, rc: Path, function: str, *arguments: str, merge: bool = True
    ) -> subprocess.CompletedProcess[str]:
        """Source ``rc`` in a fresh bash at the checkout root and run ``function`` there.

        PWD is passed explicitly because the function mounts ``$PWD``, and a
        PWD left over from this process would name another directory.
        """
        return run(
            "bash",
            "--noprofile",
            "--norc",
            "-c",
            SOURCE_AND_CALL,
            function,
            rc,
            *arguments,
            cwd=self.root,
            env={**os.environ, "PWD": str(self.root)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge else subprocess.PIPE,
        )

    def no_runtime(self) -> None:
        note("no-runtime refusal")
        # Stubs that fail `<runtime> info` make detection see "installed but
        # not answering" for all three runtimes, the same code path as "not
        # installed at all". The rest of PATH still resolves the tools the
        # setup script needs.
        stubs = self.work / "stub-bin"
        stubs.mkdir()
        for runtime in RUNTIMES:
            stub = stubs / runtime
            stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            stub.chmod(0o755)
        rc = self.work / "rc-none"
        refused = run(
            self.setup,
            "--rc",
            rc,
            env={
                **os.environ,
                "PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', '')}",
                "GCO_CONTAINER_RUNTIME": "",
                "CDK_DOCKER": "",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        show(refused.stdout)
        if refused.returncode == 0:
            raise ProofFailed("expected a non-zero exit when no runtime answers (got 0)")
        if "no container runtime" not in refused.stdout.lower():
            raise ProofFailed("expected 'no container runtime' guidance in the output")
        if BLOCK_MARKER in text_of(rc):
            raise ProofFailed(
                "rc must not contain a gco function block when no runtime is available"
            )
        say("PASS: script refused with guidance and wrote no gco function.")

    def with_runtime(self, skip_build: bool, expect_socket: str) -> None:
        self.preflight()
        rc, setup_log = self.work / "rc", self.work / "setup.log"
        self.install(rc, setup_log, skip_build)
        self.write_fixture()
        # The generated function bind-mounts ~/.aws read-only. HOME stays the
        # real one so rootless podman's image store (~/.local/share/containers)
        # is the one the build wrote to; docker is daemon-wide and finch is
        # rootful, so neither depends on HOME.
        (Path.home() / ".aws").mkdir(parents=True, exist_ok=True)
        self.prove_cli_runs(rc)
        self.prove_workspace(rc)
        self.prove_socket(rc, setup_log, expect_socket)
        self.prove_no_socket()
        note(f"ALL CHECKS PASSED for {self.runtime}")

    def preflight(self) -> None:
        note(f"preflight: {self.runtime}")
        if shutil.which(self.runtime) is None:
            raise ProofFailed(f"{self.runtime} is not on PATH")
        if not quietly(self.runtime, "info"):
            raise ProofFailed(
                f"{self.runtime} is installed but '{self.runtime} info' does not answer"
            )
        run(self.runtime, "--version")

    def install(self, rc: Path, setup_log: Path, skip_build: bool) -> None:
        """Run the setup script; it builds the image unless ``skip_build``, then installs the function."""
        command: list[str | Path] = [self.setup, "--runtime", self.runtime, "--image", self.image]
        if skip_build:
            note(
                f"using existing image: {self.image} (--skip-build); "
                "install-cli-container.sh --no-build"
            )
            if not quietly(self.runtime, "image", "inspect", self.image):
                raise ProofFailed(
                    f"--skip-build set but image '{self.image}' was not found in {self.runtime}"
                )
            with setup_log.open("w", encoding="utf-8") as sink:
                installed = run(*command, "--no-build", "--rc", rc, stdout=sink).returncode == 0
            if not installed:
                raise ProofFailed(
                    f"install-cli-container.sh failed to install the gco function for {self.runtime}"
                )
        else:
            # Building the image is the setup script's own job, so this is the
            # end-to-end proof that one run builds gco-dev and installs the
            # function. The build pulls the base image from Docker Hub, whose
            # endpoints intermittently time out on GitHub runners, so the whole
            # setup run is retried (the build and the rc write are idempotent,
            # and finished layers stay cached). In the podman job a registry
            # blip would otherwise also pass for an OCI runtime configuration
            # failure and use up one of its crun/runc attempts.
            note(
                f"setup GCO: install-cli-container.sh builds {self.image} from Dockerfile.cli "
                f"with {self.runtime} and installs the function"
            )
            if not retried(
                lambda: tee([*command, "--rc", rc], setup_log),
                "install-cli-container.sh failed",
                "registry/network error",
            ):
                raise ProofFailed(
                    f"install-cli-container.sh failed to build {self.image} / install the gco "
                    f"function for {self.runtime} (after {ATTEMPTS} attempts)"
                )
        if BLOCK_MARKER not in text_of(rc):
            raise ProofFailed("setup script did not write a gco function block")

    def write_fixture(self) -> None:
        """Write the DAG fixture into a throwaway subdirectory of the checkout.

        The DAG names its manifest by a path relative to the working directory,
        and ``gco dag validate`` checks both files exist, so a valid result
        proves the bind mount surfaced the files and that cwd is /workspace.
        """
        self.fixture = f".gco_cli_container_live.{os.getpid()}"
        directory = self.root / self.fixture
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "probe-job.yaml").write_text(
            "# placeholder job manifest for the cli-container live proof\n", encoding="utf-8"
        )
        (directory / "ci-dag.yaml").write_text(
            "name: cli-container-live-probe\n"
            "steps:\n"
            "  - name: probe\n"
            f"    manifest: {self.fixture}/probe-job.yaml\n",
            encoding="utf-8",
        )

    def prove_cli_runs(self, rc: Path) -> None:
        note("prove the real gco CLI runs through the generated function")
        completed = self.call(rc, "gco", "--version")
        version = completed.stdout.rstrip("\n")
        if completed.returncode != 0:
            show(version)
            raise ProofFailed("'gco --version' failed through the generated function")
        say(f"  gco --version -> {version}")
        if not version:
            raise ProofFailed("'gco --version' produced no output")

    def prove_workspace(self, rc: Path) -> None:
        note("prove arg-forwarding + workspace bind mount + cwd via 'gco dag validate'")
        dag = f"{self.fixture}/ci-dag.yaml"
        completed = self.call(rc, "gco", "dag", "validate", dag)
        show(completed.stdout)
        if completed.returncode != 0:
            raise ProofFailed(f"'gco dag validate {dag}' failed through the generated function")
        if "is valid" not in completed.stdout.lower():
            raise ProofFailed(
                "expected 'is valid' (workspace bind mount or cwd not wired correctly)"
            )

    def prove_socket(self, rc: Path, setup_log: Path, expect_socket: str) -> None:
        """The CLI in the function's container finds a daemon and builds through it.

        The setup script chose the socket by probing from inside the CLI image;
        here the CLI's own runtime detection has to find a daemon in a container
        started exactly the way the function starts one.
        """
        note("prove the function shares a runtime socket the container builds through")
        summary = next(
            (
                line.lstrip(" ")
                for line in text_of(setup_log).splitlines()
                if "Socket mount" in line
            ),
            "",
        )
        say(f"  {summary or 'Socket mount: (not reported)'}")
        function = text_of(rc)
        if SOCKET_TARGET not in function:
            raise ProofFailed(
                "the generated function shares no runtime socket with the container "
                f"({summary or 'no summary'})"
            )
        if expect_socket and f"-v '{expect_socket}{SOCKET_TARGET}'" not in function:
            raise ProofFailed(
                f"expected the function to share {expect_socket} ({summary or 'no summary'})"
            )
        runner = self.work / "gco-dev-run.sh"
        write_command_runner(rc, runner)
        detected = self.detect(
            runner, "the CLI's runtime detection could not run in the CLI container"
        )
        say(f"  detect_container_runtime() in the container -> {detected[0]}")
        if detected[0] != "docker":
            raise ProofFailed("the CLI found no container runtime through the shared socket")
        self.prove_build(runner)

    def detect(self, runner: Path, failure: str) -> list[str]:
        """The lines the CLI's runtime detection prints in the runner's container."""
        # stdout only: some runtimes (Finch) warn on stderr for every container start.
        completed = self.call(runner, "gco_dev_run", "python", "-c", DETECT_PY, merge=False)
        if completed.returncode != 0:
            show(completed.stderr)
            show(completed.stdout)
            raise ProofFailed(failure)
        return completed.stdout.rstrip("\n").split("\n")

    def prove_build(self, runner: Path) -> None:
        dockerfile = self.root / "Dockerfile.cli"
        base = base_image(dockerfile)
        if not base:
            raise ProofFailed(f"no FROM line in {dockerfile} to build the proof image on")
        (self.root / self.fixture / "Dockerfile.build-proof").write_text(
            BUILD_PROOF_DOCKERFILE.format(base=base), encoding="utf-8"
        )
        self.build_tag = f"gco-cli-container-live-build:{os.getpid()}"

        def build() -> bool:
            completed = self.call(
                runner,
                "gco_dev_run",
                "docker",
                "build",
                "--platform",
                "linux/amd64",
                "-t",
                self.build_tag,
                "-f",
                f"{self.fixture}/Dockerfile.build-proof",
                self.fixture,
            )
            if completed.returncode != 0:
                show("\n".join(completed.stdout.rstrip("\n").split("\n")[-15:]))
            return completed.returncode == 0

        if not retried(build, "the build through the socket failed", "registry error"):
            raise ProofFailed(
                f"'docker build' through the shared socket failed (after {ATTEMPTS} attempts)"
            )
        say(
            "  docker build --platform linux/amd64 (RUN --mount) through the socket -> "
            f"{self.build_tag}"
        )
        if not quietly(self.runtime, "image", "inspect", self.build_tag):
            raise ProofFailed(
                f"the image built through the socket is not in {self.runtime}'s image store, "
                "so CDK could not push it"
            )
        say(f"  {self.runtime} image inspect {self.build_tag} -> present in the runtime store")

    def prove_no_socket(self) -> None:
        """A function installed with --no-socket finds no runtime, and the CLI says what to do."""
        note("prove --no-socket shares no socket and the CLI explains the CLI container's options")
        rc = self.work / "rc-no-socket"
        installed = run(
            self.setup,
            "--runtime",
            self.runtime,
            "--image",
            self.image,
            "--no-build",
            "--no-socket",
            "--rc",
            rc,
            stdout=subprocess.DEVNULL,
        )
        if installed.returncode != 0:
            raise ProofFailed(
                "install-cli-container.sh --no-socket failed to install the gco function for "
                f"{self.runtime}"
            )
        if SOCKET_TARGET in text_of(rc):
            raise ProofFailed("the --no-socket function still shares a runtime socket")
        runner = self.work / "gco-dev-run-no-socket.sh"
        write_command_runner(rc, runner)
        detected = self.detect(
            runner, "the CLI's runtime detection could not run in the --no-socket CLI container"
        )
        show("\n".join(detected))
        if detected[0] != "None":
            raise ProofFailed(
                "the CLI found a container runtime although the function shares no socket"
            )
        if not any(NO_RUNTIME_ADVICE in line for line in detected):
            raise ProofFailed("expected the CLI container's 'no runtime' advice from the CLI")

    def cleanup(self) -> None:
        shutil.rmtree(self.work, ignore_errors=True)
        if self.fixture:
            shutil.rmtree(self.root / self.fixture, ignore_errors=True)
        if self.build_tag:
            quietly(self.runtime, "image", "rm", self.build_tag)


def parse_arguments(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="cli_container_live.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("runtime", nargs="?", choices=RUNTIMES, help="the runtime to prove")
    parser.add_argument(
        "--no-runtime", action="store_true", help="prove the refusal when no runtime answers"
    )
    parser.add_argument(
        "--skip-build", action="store_true", help="reuse an existing image instead of building"
    )
    parser.add_argument("--image", default="gco-dev", help="the CLI image (default: gco-dev)")
    parser.add_argument(
        "--expect-socket", default="", metavar="PATH", help="the socket the function must share"
    )
    arguments = parser.parse_args(argv)
    if arguments.no_runtime == bool(arguments.runtime):
        parser.error("give one of a runtime (docker, finch or podman) and --no-runtime")
    return arguments


def repo_root() -> Path:
    """The checkout to prove: normally the one this script lives in."""
    override = os.environ.get("GCO_CLI_CONTAINER_LIVE_REPO_ROOT")
    return Path(os.path.abspath(override or Path(__file__).resolve().parents[2]))


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(sys.argv[1:] if argv is None else argv)
    proof = Proof(
        repo_root(),
        arguments.runtime or "",
        arguments.image,
        Path(tempfile.mkdtemp(prefix="gco-cli-container-live.")),
    )
    try:
        if not (proof.setup.is_file() and os.access(proof.setup, os.X_OK)):
            raise ProofFailed(f"setup script not found or not executable: {proof.setup}")
        if arguments.no_runtime:
            proof.no_runtime()
        else:
            proof.with_runtime(arguments.skip_build, arguments.expect_socket)
    except ProofFailed as failure:
        print(f"FAIL: {failure}", file=sys.stderr, flush=True)
        return 1
    finally:
        proof.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
