"""Running the AWS CDK CLI.

``CdkCliMixin`` finds the dependency-locked ``cdk`` executable, checks that the
CDK Python packages are importable, and runs each CDK command in its own
process group, with the generated assets prepared and the run-scoped
``--context`` pairs added. A SIGTERM, a timeout or
``cancel_active_cdk_processes`` terminates every running CDK process group.
When a command fails because the CDK CLI is older than the CDK library, the
error says so.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import signal
import site
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Lock, Thread, current_thread, main_thread
from types import FrameType
from typing import Any

from .asset_builds import AssetBuildsMixin
from .base import logger

# Python packages ``app.py`` imports at CDK synth time. They ship in the
# optional ``[cdk]`` extra (see pyproject.toml), NOT the base install, so a
# lightweight ``uvx`` / ``pip install`` of ``gco-cli`` that skips the extra
# cannot synthesize or deploy. ``StackManager._ensure_cdk_toolchain`` checks
# for these before invoking ``cdk`` so a missing toolchain is actionable.
_CDK_TOOLCHAIN_MODULES = ("aws_cdk", "cdk_nag")
# The CDK subcommands that evaluate app.py.
_CDK_APP_COMMANDS = frozenset({"deploy", "destroy", "diff", "list", "synth"})
# Part of what the CDK CLI prints when the cloud assembly app.py wrote is
# newer than the CLI can read: "This CDK CLI is not compatible with the CDK
# library used by your application. Please upgrade the CLI to the latest
# version. (Cloud assembly schema version mismatch: Maximum schema version
# supported is 54.x.x, but found 55.0.0. You need at least CLI version
# 2.1147.0 to read this manifest.)"
_CDK_SCHEMA_MISMATCH_MARKER = "Cloud assembly schema version mismatch"
# Serializes the lookup in _cdk_library_minimum_cli_version: parallel deploys
# can fail together, and every jsii call goes through one kernel process.
_CDK_LIBRARY_LOOKUP_LOCK = Lock()

#: A CloudFormation stack name: a letter, then letters, digits and hyphens, at
#: most 128 characters in all. Every line ``cdk list`` prints must be one.
_CLOUDFORMATION_STACK_NAME = re.compile(r"[A-Za-z][-A-Za-z0-9]{0,127}")


def _cdk_version_key(version: str) -> tuple[int, int, int] | None:
    """``"2.1147.0"`` as ``(2, 1147, 0)``; ``None`` for anything else."""
    parts = version.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return None
    return int(parts[0]), int(parts[1]), int(parts[2])


def _cdk_library_minimum_cli_version() -> str | None:
    """The oldest CDK CLI that can read the cloud assembly the CDK library writes.

    Read from ``aws_cdk.cloud_assembly_schema`` in this environment, which is
    the one app.py synthesizes with (see ``StackManager._ensure_cdk_toolchain``).
    ``None`` when the library does not say or cannot be loaded.
    """
    with _CDK_LIBRARY_LOOKUP_LOCK:
        try:
            from aws_cdk.cloud_assembly_schema import Manifest

            version = Manifest.cli_version()
        except Exception:  # best-effort: only a hint depends on it
            return None
    return str(version) if version else None


class CdkToolchainError(RuntimeError):
    """The CDK Python toolchain (``aws-cdk-lib`` / ``cdk-nag``) is not
    importable in the environment that will run ``cdk``.

    Raised before shelling out to ``cdk`` so operators get a clear install
    hint instead of the cryptic ``ImportError: cannot import name 'App' from
    'aws_cdk'`` that the ``python3 app.py`` synth subprocess would otherwise
    emit from a base (extra-less) install.
    """


#: Seconds each CDK process group gets to exit after SIGTERM (``taskkill`` on
#: Windows) before it is killed. Every active group is terminated at once, so a
#: cancelled stack command spends at most this long stopping CDK. The MCP
#: long-task runner waits longer than this before it kills ``gco`` itself
#: (``_CANCEL_GRACE_SECONDS`` in ``gco_mcp/tools/_long_task.py``; a test pins the
#: relation), so cancelling an MCP deploy/destroy task stops CDK instead of
#: orphaning it.
CDK_TERMINATE_GRACE_SECONDS = 30


class StackOperationTerminated(SystemExit):
    """SIGTERM arrived while CDK was running; exits with status 143.

    A ``SystemExit`` so the ``except Exception`` handlers of the stack
    commands and orchestration cannot swallow it and start the next CDK run.
    """


@contextmanager
def _sigterm_raises_terminated() -> Iterator[None]:
    """Turn SIGTERM into ``StackOperationTerminated`` while CDK runs.

    CDK starts in its own session, so a SIGTERM that kills this process
    outright (an MCP task cancel sends one) leaves CDK deploying or destroying
    with no parent. Raising instead unwinds through ``_run_cdk`` and the
    parallel helpers, which terminate every CDK process group. Only the main
    thread can install a handler; the previous one is restored afterwards.
    """
    if current_thread() is not main_thread():
        yield
        return

    previous_handler = signal.getsignal(signal.SIGTERM)

    def terminate_handler(signum: int, frame: FrameType | None) -> None:
        raise StackOperationTerminated(128 + signum)

    signal.signal(signal.SIGTERM, terminate_handler)
    try:
        yield
    finally:
        # ``None`` means a handler installed outside Python; the default is
        # the closest restorable one.
        signal.signal(
            signal.SIGTERM, previous_handler if previous_handler is not None else signal.SIG_DFL
        )


class CdkCliMixin(AssetBuildsMixin):
    """Find, run and stop the CDK CLI."""

    def _find_cdk(self) -> str:
        """Find the dependency-locked CDK executable when available."""
        # Prefer the repository's locked tool when ``npm ci`` has populated it.
        local_cdk = self.project_root / "node_modules" / ".bin" / "cdk"
        if local_cdk.is_file():
            return str(local_cdk)

        # Fall back to PATH for installed distributions that do not include
        # the repository's root npm graph.
        try:
            result = subprocess.run(["which", "cdk"], capture_output=True, text=True, check=True)
            return result.stdout.strip()
        except subprocess.CalledProcessError:
            pass

        # Check common global-install locations.
        for path in ["/usr/local/bin/cdk", "~/.npm-global/bin/cdk"]:
            expanded = os.path.expanduser(path)
            if os.path.exists(expanded):
                return expanded

        raise CdkToolchainError(
            "AWS CDK CLI is not installed. Run "
            "'npm ci --ignore-scripts --no-audit --no-fund' at the project root "
            "to install the dependency-locked CLI."
        )

    def _get_python_path(self) -> str:
        """
        Get PYTHONPATH that includes the current Python's site-packages.

        This is critical for pipx installations where CDK runs `python3 app.py`
        using the system Python, which doesn't have aws_cdk installed.
        By setting PYTHONPATH, we ensure CDK's subprocess can find our modules.
        """
        # Get all site-packages directories from the current Python
        site_packages = site.getsitepackages()

        # Also include user site-packages if available
        user_site = site.getusersitepackages()
        if user_site and os.path.isdir(user_site):
            site_packages.append(user_site)

        # Include the directory that contains the cli package (for editable installs)
        current_module_dir = Path(__file__).parent.parent.parent
        if current_module_dir.exists():
            site_packages.append(str(current_module_dir))

        # Combine with existing PYTHONPATH if any
        existing_path = os.environ.get("PYTHONPATH", "")
        all_paths = site_packages + ([existing_path] if existing_path else [])

        return os.pathsep.join(all_paths)

    def _ensure_cdk_toolchain(self) -> None:
        """Preflight the CDK Python toolchain before invoking ``cdk``.

        Infra operations run ``python3 app.py`` (via the Node ``cdk`` CLI),
        which imports ``aws_cdk`` and ``cdk_nag``. Those ship in the optional
        ``[cdk]`` extra — a base ``uvx`` / ``pip`` install of ``gco-cli`` does
        not include them, so the synth subprocess fails with a cryptic
        ``ImportError: cannot import name 'App' from 'aws_cdk'``. Detect the
        missing toolchain up front and raise :class:`CdkToolchainError` with an
        actionable install hint instead.
        """
        missing = [m for m in _CDK_TOOLCHAIN_MODULES if importlib.util.find_spec(m) is None]
        if not missing:
            return
        raise CdkToolchainError(
            "CDK toolchain not available: cannot import "
            + ", ".join(missing)
            + ".\nInfrastructure operations (deploy / synth / diff / list / destroy / "
            "bootstrap) need the CDK Python packages installed in the SAME "
            "environment as the `gco` CLI, plus a repository checkout providing "
            "`app.py` and `cdk.json`.\n"
            "Install the `[cdk]` extra one of these ways:\n"
            '  - uv:  uv tool install "gco-cli[cdk] @ '
            'git+https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws.git@<tag>"\n'
            '  - pip: pip install -e ".[cdk,mcp]"   (from a clone)\n'
            "  - or use the CLI container (see QUICKSTART.md), which bundles the "
            "full toolchain.\n"
            "See gco_mcp/README.md (Setup) for the deploy-capable configuration."
        )

    @staticmethod
    def _terminate_cdk_process(process: Any) -> None:
        """Terminate one complete CDK process tree with a bounded grace period."""
        if process.poll() is not None:
            return

        if os.name == "nt":
            taskkill = shutil.which("taskkill.exe") or shutil.which("taskkill")

            def terminate_tree(*, force: bool) -> bool:
                if taskkill is None:
                    return False
                command = [taskkill, "/PID", str(process.pid), "/T"]
                if force:
                    command.append("/F")
                try:
                    result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - resolved Windows system utility and numeric child PID
                        command,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=30,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except OSError, subprocess.TimeoutExpired:
                    return False
                return result.returncode == 0

            terminate_tree(force=False)
            try:
                process.wait(timeout=CDK_TERMINATE_GRACE_SECONDS)
            except OSError, subprocess.TimeoutExpired:
                terminate_tree(force=True)
                if process.poll() is None:
                    process.kill()
                process.wait()
            return

        # killpg raises ProcessLookupError, or PermissionError on macOS when
        # only the group's zombie leader is left, once nothing in the group
        # can be signalled. That happens when CDK exits between the poll()
        # above and the signal; poll() also returns None while another
        # thread holds the Popen wait lock. The group is gone then, so the
        # wait below reaps it instead of the error escaping.
        try:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=CDK_TERMINATE_GRACE_SECONDS)
        except OSError, subprocess.TimeoutExpired:
            if process.poll() is None:
                try:
                    with suppress(ProcessLookupError, PermissionError):
                        os.killpg(process.pid, signal.SIGKILL)
                finally:
                    process.wait()

    def cancel_active_cdk_processes(self) -> None:
        """Prevent new CDK work and terminate every process group currently registered.

        The groups are terminated concurrently, so stopping a parallel batch
        takes one ``CDK_TERMINATE_GRACE_SECONDS`` window however many workers
        were running, not one window per worker. That keeps the whole cleanup
        inside the MCP runner's grace period before it kills ``gco``.
        """
        self._cdk_cancel_event.set()
        with self._active_cdk_lock:
            processes = list(self._active_cdk_processes.values())
        terminators = [
            Thread(
                target=self._terminate_cdk_process,
                args=(process,),
                name=f"gco-cdk-terminate-{process.pid}",
                daemon=True,
            )
            for process in processes
        ]
        for terminator in terminators:
            terminator.start()
        for terminator in terminators:
            terminator.join()

    def _run_cdk(
        self,
        command: list[str],
        capture_output: bool = False,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        prepare_assets: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Run a CDK command.

        Args:
            command: CDK subcommand argv (e.g. ``["destroy", "gco-us-east-1", "--force"]``).
            capture_output: Capture stdout / stderr instead of streaming.
            env: Extra env vars merged onto the parent process environment.
            timeout: Wall-clock timeout in seconds. ``None`` (default) waits
                forever — preserving the old behaviour for ``synth`` / ``list``.
                When set, on timeout we send SIGTERM, give the CDK process up
                to ``CDK_TERMINATE_GRACE_SECONDS`` (30) to exit cleanly, then SIGKILL, and finally
                re-raise ``subprocess.TimeoutExpired`` so callers can decide
                how to handle a hung subprocess. ``deploy()`` and ``destroy()``
                pass a per-stack budget so a wedged ``cdk destroy`` (e.g. its
                post-delete polling loop hanging after CloudFormation has
                already finished) can't block the orchestrator forever.
            prepare_assets: Prepare the generated Lambda assets before a
                command that evaluates app.py (the default). ``deploy()``,
                ``synth()`` and ``diff()`` pass ``False``: they have just
                prepared them, and hashing the build trees again costs seconds
                per call. Freshness does not depend on it: app.py revalidates
                every asset under shared locks while it synthesizes and
                rebuilds one whose sources changed in between.
        """
        # Fail fast with an actionable message when the CDK Python toolchain
        # isn't importable (e.g. a base uvx/pip install without the [cdk]
        # extra), instead of letting the ``python3 app.py`` subprocess surface
        # a cryptic ImportError.
        self._ensure_cdk_toolchain()

        # These commands all evaluate app.py, including list and destroy. The
        # stack graph references ignored generated Lambda assets, so prepare
        # them centrally rather than relying on individual command wrappers.
        if command and command[0] in _CDK_APP_COMMANDS:
            if prepare_assets:
                self._ensure_lambda_build()
            # Apply registered context overrides uniformly to every
            # app-evaluating command so deploy, destroy, and the stack listing
            # all synthesize the same graph (see set_extra_cdk_context).
            for key, value in sorted(self._extra_cdk_context.items()):
                command = [*command, "--context", f"{key}={value}"]

        full_env = os.environ.copy()
        full_env.update(self._cdk_environment)

        # Inject PYTHONPATH so CDK's python3 subprocess can find aws_cdk
        # This is essential for pipx installations
        full_env["PYTHONPATH"] = self._get_python_path()

        if env:
            full_env.update(env)

        cdk_path = self._cdk_path
        if cdk_path is None:
            cdk_path = self._find_cdk()
            self._cdk_path = cdk_path
        cdk_cmd = [cdk_path, *command]

        if self._cdk_cancel_event.is_set():
            raise RuntimeError("CDK operation cancelled before process start")
        popen_kwargs: dict[str, Any] = {
            "cwd": self.project_root,
            "stdout": subprocess.PIPE if capture_output else None,
            "stderr": subprocess.PIPE if capture_output else None,
            "text": True,
            "env": full_env,
            "start_new_session": os.name == "posix",
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(
                subprocess,
                "CREATE_NEW_PROCESS_GROUP",
                0,
            )
        # From the start of the process to its cleanup, SIGTERM raises here
        # instead of killing this process, so the cleanup below always runs.
        with _sigterm_raises_terminated():
            process = subprocess.Popen(  # nosemgrep: dangerous-subprocess-use-audit - static CDK argv, no shell
                cdk_cmd,
                **popen_kwargs,
            )
            try:
                with self._active_cdk_lock:
                    self._active_cdk_processes[process.pid] = process
                if self._cdk_cancel_event.is_set():
                    raise RuntimeError("CDK operation cancelled during process start")
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                self._terminate_cdk_process(process)
                logger.warning(
                    "cdk command timed out after %ss: %s",
                    timeout,
                    " ".join(cdk_cmd),
                )
                raise subprocess.TimeoutExpired(
                    cdk_cmd,
                    exc.timeout,
                    output=exc.output,
                    stderr=exc.stderr,
                ) from exc
            except BaseException:
                self._terminate_cdk_process(process)
                raise
            finally:
                with self._active_cdk_lock:
                    self._active_cdk_processes.pop(process.pid, None)
        result = subprocess.CompletedProcess(
            cdk_cmd,
            process.returncode,
            stdout=stdout or "",
            stderr=stderr or "",
        )
        if result.returncode != 0 and command and command[0] in _CDK_APP_COMMANDS:
            hint = self._cdk_cli_mismatch_hint(
                cdk_path,
                full_env,
                f"{result.stdout}\n{result.stderr}" if capture_output else None,
            )
            if hint is not None and capture_output:
                result.stderr = f"{result.stderr.rstrip()}\n\nLikely cause: {hint}\n"
            elif hint is not None:
                print(f"\n  Likely cause: {hint}")
        return result

    @staticmethod
    def _cdk_cli_version(cdk_path: str, env: Mapping[str, str]) -> str | None:
        """The version ``cdk --version`` prints, or ``None`` when it cannot be read."""
        try:
            result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - static CDK argv, no shell
                [cdk_path, "--version"],
                capture_output=True,
                text=True,
                env=dict(env),
                timeout=60,
                check=False,
            )
        except Exception:  # best-effort: only a hint depends on it
            return None
        words = str(result.stdout or "").split()
        if result.returncode != 0 or not words or _cdk_version_key(words[0]) is None:
            return None
        return words[0]

    def _cdk_cli_mismatch_hint(
        self, cdk_path: str, env: Mapping[str, str], output: str | None
    ) -> str | None:
        """Explain a failed CDK command whose CLI is older than the CDK library.

        ``output`` is the command's captured stdout and stderr, or ``None``
        when it went to the terminal. Captured output must carry the CDK CLI's
        schema-mismatch message. Output on the terminal cannot be read, so the
        CLI's version is compared with the oldest the library accepts instead:
        an older CLI fails every command that synthesizes the app. ``None``
        when neither shows the mismatch.
        """
        if output is not None and _CDK_SCHEMA_MISMATCH_MARKER not in output:
            return None
        cli_version = self._cdk_cli_version(cdk_path, env)
        if output is None and cli_version is None:
            return None
        minimum = _cdk_library_minimum_cli_version()
        if output is None:
            cli_key = _cdk_version_key(cli_version or "")
            minimum_key = _cdk_version_key(minimum or "")
            if cli_key is None or minimum_key is None or cli_key >= minimum_key:
                return None
        local_cli = Path(self.project_root) / "node_modules" / ".bin" / "cdk"
        ran = f"{cdk_path} ({cli_version})" if cli_version else cdk_path
        needs = f", and the CDK library needs CLI {minimum} or later" if minimum else ""
        hint = (
            f"the CDK CLI is older than the CDK library app.py synthesizes with: gco ran "
            f"{ran}{needs}. Run 'npm ci --ignore-scripts --no-audit --no-fund' at the "
            "project root to install the CLI package-lock.json pins"
        )
        if Path(cdk_path) != local_cli:
            hint += (
                f". gco runs {local_cli} when it exists and the cdk on PATH otherwise; "
                f"'npm install --global aws-cdk@{minimum or 'latest'}' upgrades the one on PATH"
            )
        return (
            f"{hint}. In the CLI container, run ./scripts/install-cli-container.sh on the host "
            "to rebuild the image."
        )

    def list_stacks(self) -> list[str]:
        """List all available CDK stacks, or the ones :meth:`set_stack_list` named."""
        if self._stack_list is not None:
            return list(self._stack_list)
        # stdout is parsed as one stack name per line, so it must carry
        # nothing else. With CI set (every GitHub Actions runner sets it) the
        # CDK CLI routes its own log lines to stdout instead of stderr, and a
        # warning such as "current credentials could not be used to assume
        # '...lookup-role...', but are for the right account. Proceeding
        # anyway." then reads as a stack name. --no-ci keeps the logs on
        # stderr whatever the environment says.
        result = self._run_cdk(["list", "--no-ci"], capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(f"Failed to list stacks: {result.stderr}")
        names = [s.strip() for s in result.stdout.strip().split("\n") if s.strip()]
        # The CDK app shares that stdout, so a line it printed would be taken
        # for a stack and deployed, destroyed or described. Refuse it here,
        # before any of that starts.
        stray = [name for name in names if not _CLOUDFORMATION_STACK_NAME.fullmatch(name)]
        if stray:
            raise RuntimeError(
                "cdk list printed lines that are not CloudFormation stack names, so the CDK "
                f"app wrote them to its stdout: {', '.join(repr(line) for line in stray[:5])}. "
                "Send the app's own output to stderr."
            )
        return names

    def synth(self, stack_name: str | None = None, quiet: bool = True) -> str:
        """Synthesize CloudFormation templates from source-current assets."""
        self._ensure_lambda_build()
        cmd = ["synth"]
        if stack_name:
            cmd.append(stack_name)
        if quiet:
            cmd.append("--quiet")

        result = self._run_cdk(cmd, capture_output=True, prepare_assets=False)
        if result.returncode != 0:
            raise RuntimeError(f"CDK synth failed: {result.stderr}")
        return str(result.stdout)

    def diff(self, stack_name: str | None = None) -> str:
        """Show diff between deployed and source-current local stacks."""
        self._ensure_lambda_build()
        cmd = ["diff", "--no-color"]
        if stack_name:
            cmd.append(stack_name)

        result = self._run_cdk(cmd, capture_output=True, prepare_assets=False)
        # diff returns non-zero if there are differences, which is expected
        return str(result.stdout or result.stderr)
