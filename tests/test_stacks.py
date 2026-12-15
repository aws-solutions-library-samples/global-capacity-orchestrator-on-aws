"""
Tests for cli/stacks/ — the stack management helpers used by `gco stacks`
commands. `cli.stacks.deploy._detect_container_runtime` — `CDK_DOCKER` env
override, docker selected when on PATH and `docker info` returns 0, finch
fallback when docker isn't running, `None` when nothing is available, and
`docker info` timeout handling. Autouse fixture resets the module-level runtime
cache so tests run in any order. Also the Lambda asset locks with real `flock`
contention: consumers never see a publish's rename gap, fresh assets are
validated under shared locks only, a publisher waiting for the exclusive lock
behind a session-long shared lock returns once another process has published a
fresh build (and still times out when none does), and the warning and timeout
name the lock file. `StackManager.get_stack_status` returns `None` only for
CloudFormation's "does not exist" answer and raises every other failure
(denied, throttled, malformed), so an unreadable stack is never taken for an
absent one. Stuck-stack recovery deletes the log groups a rolled-back stack
left (names read before the stack is deleted, groups deleted after it), leaves
them to the caller under strict ownership, keeps them when the stack cannot be
deleted, and carries on when they cannot be read.

Focuses on _detect_container_runtime: CDK_DOCKER env override takes
priority, docker is selected when the binary is on PATH and
`docker info` returns 0, finch is the fallback when docker isn't
running, and None is returned when nothing is available. Also covers
docker info timeout handling. Uses an autouse fixture to reset the
module-level runtime cache so tests run in any order.
"""

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Event, Thread
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

#: The helm-installer asset's project inputs (``_HELM_CDK_ASSET.project_inputs``):
#: the fixtures below write a ``requirements-lock.txt`` so the CLI's own
#: freshness checks, which include it, accept their builds.
HELM_PROJECT_INPUTS = ("requirements-lock.txt",)


class _FakePopenProcess:
    """Deterministic ``Popen`` process used by direct ``_run_cdk`` tests."""

    def __init__(
        self,
        *,
        pid=4242,
        returncode=0,
        stdout=None,
        stderr=None,
        communicate_error=None,
        wait_errors=(),
    ):
        self.pid = pid
        self.returncode = None
        self._completed_returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._communicate_error = communicate_error
        self._wait_errors = list(wait_errors)
        self.communicate_timeouts = []
        self.poll_calls = 0
        self.wait_timeouts = []
        self.terminate_calls = 0
        self.kill_calls = 0

    def communicate(self, timeout=None):
        self.communicate_timeouts.append(timeout)
        if self._communicate_error is not None:
            raise self._communicate_error
        self.returncode = self._completed_returncode
        return self._stdout, self._stderr

    def poll(self):
        self.poll_calls += 1
        return self.returncode

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self._wait_errors:
            raise self._wait_errors.pop(0)
        self.returncode = self._completed_returncode
        return self.returncode

    def terminate(self):
        self.terminate_calls += 1

    def kill(self):
        self.kill_calls += 1


class TestPlatformCompatibility:
    """The CLI module imports and locks configuration on every supported OS."""

    def test_stacks_import_does_not_require_posix_fcntl(self):
        """Windows can import the stack CLI even though ``fcntl`` is absent."""
        project_root = Path(__file__).resolve().parents[1]
        script = """
import builtins

real_import = builtins.__import__


def import_without_fcntl(name, globals=None, locals=None, fromlist=(), level=0):
    if name == "fcntl":
        raise ModuleNotFoundError("fcntl is unavailable on this platform")
    return real_import(name, globals, locals, fromlist, level)


builtins.__import__ = import_without_fcntl
import cli.stacks  # noqa: F401
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    def test_config_lock_contention_uses_windows_specific_guidance(
        self, tmp_path, monkeypatch, caplog
    ):
        """Configuration waits never emit asset or POSIX-only diagnostics."""
        import errno
        import logging

        import cli.stacks as stacks_module

        fake_msvcrt = MagicMock()
        fake_msvcrt.LK_NBLCK = 1
        fake_msvcrt.LK_UNLCK = 2
        fake_msvcrt.locking.side_effect = OSError(errno.EACCES, "lock is held")
        monkeypatch.setenv("GCO_CONFIG_LOCK_TIMEOUT_SECONDS", "0.01")
        lock_path = tmp_path / ".gco-config.lock"

        with (
            lock_path.open("a+b") as lock_file,
            patch.object(stacks_module.file_locks.os, "name", "nt"),
            patch.dict(sys.modules, {"msvcrt": fake_msvcrt}),
            caplog.at_level(logging.WARNING, logger="cli.stacks"),
            pytest.raises(TimeoutError, match="GCO_CONFIG_LOCK_TIMEOUT_SECONDS"),
        ):
            stacks_module._acquire_file_lock(
                lock_file,
                exclusive=True,
                purpose="configuration",
            )

        messages = [record.getMessage() for record in caplog.records]
        assert any("configuration lock" in message for message in messages)
        assert all("asset lock" not in message and "lsof" not in message for message in messages)


class TestContainerRuntimeDetection:
    """Tests for container runtime detection."""

    @pytest.fixture(autouse=True)
    def reset_runtime_cache(self):
        """Reset the container runtime cache before each test."""
        import cli.stacks as stacks_module

        stacks_module.deploy._container_runtime_probe = None
        yield
        stacks_module.deploy._container_runtime_probe = None

    def test_detect_cdk_docker_env_var(self):
        """Test that CDK_DOCKER env var is respected."""
        from cli.stacks import _detect_container_runtime

        with patch.dict(os.environ, {"CDK_DOCKER": "podman"}):
            result = _detect_container_runtime()
            assert result == "podman"

    def test_detect_docker_available(self):
        """Test detection when docker is available and running."""
        from cli.stacks import _detect_container_runtime

        with patch.dict(os.environ, {}, clear=True):
            # Remove CDK_DOCKER if set
            os.environ.pop("CDK_DOCKER", None)

            with patch("shutil.which") as mock_which:
                mock_which.return_value = "/usr/bin/docker"

                with patch("subprocess.run") as mock_run:
                    mock_run.return_value = MagicMock(returncode=0)
                    result = _detect_container_runtime()
                    assert result == "docker"

    def test_detect_docker_not_running(self):
        """Test fallback to finch when docker is not running."""
        from cli.stacks import _detect_container_runtime

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("CDK_DOCKER", None)

            with patch("shutil.which") as mock_which:

                def which_side_effect(cmd):
                    if cmd == "docker":
                        return "/usr/bin/docker"
                    if cmd == "finch":
                        return "/usr/local/bin/finch"
                    return None

                mock_which.side_effect = which_side_effect

                with patch("subprocess.run") as mock_run:

                    def run_side_effect(cmd, **kwargs):
                        if cmd[0] == "docker":
                            return MagicMock(returncode=1)  # Docker not running
                        if cmd[0] == "finch":
                            return MagicMock(returncode=0)  # Finch running
                        return MagicMock(returncode=1)

                    mock_run.side_effect = run_side_effect
                    result = _detect_container_runtime()
                    assert result == "finch"

    def test_detect_no_runtime_available(self):
        """Test when no container runtime is available."""
        from cli.stacks import _detect_container_runtime

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("CDK_DOCKER", None)

            with patch("shutil.which") as mock_which:
                mock_which.return_value = None
                result = _detect_container_runtime()
                assert result is None

    def test_detect_docker_timeout(self):
        """Test handling of docker info timeout."""
        from cli.stacks import _detect_container_runtime

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("CDK_DOCKER", None)

            with patch("shutil.which") as mock_which:
                mock_which.return_value = "/usr/bin/docker"

                with patch("subprocess.run") as mock_run:
                    mock_run.side_effect = subprocess.TimeoutExpired("docker", 5)
                    result = _detect_container_runtime()
                    # Should return None since docker timed out and finch not found
                    assert result is None


class TestStackManager:
    """Tests for StackManager class."""

    def test_initialization_defers_cdk_and_asset_builds(self):
        """CloudFormation-only commands construct a manager without local tooling."""
        from cli.stacks import StackManager

        config = MagicMock()
        with (
            patch.object(StackManager, "_find_cdk") as find_cdk,
            patch.object(StackManager, "_ensure_lambda_build") as ensure_build,
        ):
            manager = StackManager(config)

        assert manager.config == config
        assert manager.project_root is not None
        assert manager._cdk_path is None
        find_cdk.assert_not_called()
        ensure_build.assert_not_called()

    def test_shared_asset_preparation_uses_the_requested_project_root(self, tmp_path):
        """Raw and in-process CDK callers can invoke the production builder."""
        from cli.stacks import StackManager, prepare_cdk_assets

        prepared_roots = []

        def record_prepare(manager):
            prepared_roots.append(manager.project_root)

        with patch.object(StackManager, "_ensure_lambda_build", record_prepare):
            prepare_cdk_assets(tmp_path)

        assert prepared_roots == [tmp_path]

    def test_find_project_root_with_cdk_json(self):
        """Test finding project root when cdk.json exists."""
        from cli.stacks import StackManager

        with tempfile.TemporaryDirectory() as tmpdir:
            # Create cdk.json
            cdk_path = Path(tmpdir) / "cdk.json"
            cdk_path.write_text("{}")

            with patch("pathlib.Path.cwd", return_value=Path(tmpdir)):
                config = MagicMock()
                manager = StackManager(config, project_root=Path(tmpdir))
                assert manager.project_root == Path(tmpdir)

    def test_find_cdk_in_path(self):
        """Test finding CDK executable in PATH."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("pathlib.Path.is_file", return_value=False),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="/usr/local/bin/cdk\n")
            manager = StackManager(config)
            assert manager._find_cdk() == "/usr/local/bin/cdk"
            assert manager._cdk_path is None

    def test_find_cdk_missing_install_is_actionable(self):
        """A missing CDK CLI points to the dependency-locked root install."""
        from cli.stacks import CdkToolchainError, StackManager

        config = MagicMock()

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = subprocess.CalledProcessError(1, "which")

            with (
                patch("os.path.exists", return_value=False),
                patch("pathlib.Path.is_file", return_value=False),
            ):
                manager = StackManager(config)
                with pytest.raises(CdkToolchainError, match="npm ci"):
                    manager._find_cdk()


class TestCdkAssetConsumerLocking:
    """Concurrent publishers cannot expose missing or mixed CDK asset trees."""

    @staticmethod
    def _write_fresh_helm_asset(stacks_module, root: Path, content: str) -> tuple[Path, Path]:
        source_dir = root / "lambda" / "helm-installer"
        build_dir = root / "lambda" / "helm-installer-build"
        source_dir.mkdir(parents=True)
        build_dir.mkdir(parents=True)
        (root / "requirements-lock.txt").write_text("pyyaml==6.0.3\n", encoding="utf-8")
        (source_dir / "handler.py").write_text(content, encoding="utf-8")
        (build_dir / "handler.py").write_text(content, encoding="utf-8")
        inputs = stacks_module._asset_input_digests(
            source_dir, source_inputs=None, project_inputs=HELM_PROJECT_INPUTS
        )
        assert inputs is not None
        stacks_module._write_build_manifest(build_dir, inputs.source, inputs.project)
        assert stacks_module._asset_build_is_fresh_unlocked(
            source_dir,
            build_dir,
            source_inputs=None,
            project_inputs=HELM_PROJECT_INPUTS,
        )
        return source_dir, build_dir

    @staticmethod
    def _stage_helm_asset(
        stacks_module,
        source_dir: Path,
        build_dir: Path,
        content: str,
        *,
        update_source: bool,
    ) -> Path:
        if update_source:
            (source_dir / "handler.py").write_text(content, encoding="utf-8")
        staging_dir = build_dir.with_name(f".{build_dir.name}.staging-test")
        staging_dir.mkdir()
        (staging_dir / "handler.py").write_text(content, encoding="utf-8")
        inputs = stacks_module._asset_input_digests(
            source_dir, source_inputs=None, project_inputs=HELM_PROJECT_INPUTS
        )
        assert inputs is not None
        stacks_module._write_build_manifest(staging_dir, inputs.source, inputs.project)
        return staging_dir

    def test_consumer_waits_through_publish_rename_gap(self, tmp_path):
        """A consumer never observes the absent final path between both renames."""
        import cli.stacks as stacks_module

        source_dir, build_dir = self._write_fresh_helm_asset(
            stacks_module,
            tmp_path,
            "old-version",
        )
        staging_dir = self._stage_helm_asset(
            stacks_module,
            source_dir,
            build_dir,
            "new-version",
            update_source=True,
        )
        publisher_in_gap = Event()
        resume_publisher = Event()
        consumer_entered = Event()
        failures: list[BaseException] = []
        observed: list[str] = []
        original_replace = os.replace

        def pausing_replace(source, target):
            original_replace(source, target)
            target_path = Path(target)
            if Path(source) == build_dir and target_path.name.startswith(
                f".{build_dir.name}.backup-"
            ):
                publisher_in_gap.set()
                if not resume_publisher.wait(5):
                    raise TimeoutError("publisher was not released")

        def publish() -> None:
            try:
                with (
                    patch.object(stacks_module.assets.os, "replace", side_effect=pausing_replace),
                    stacks_module._lambda_asset_lock(build_dir, exclusive=True),
                ):
                    stacks_module._publish_staged_asset(staging_dir, build_dir)
            except Exception as exc:  # pragma: no cover - surfaced by assertion below
                failures.append(exc)

        def consume() -> None:
            try:
                with stacks_module.cdk_asset_consumer(tmp_path):
                    observed.append((build_dir / "handler.py").read_text(encoding="utf-8"))
                    assert stacks_module._asset_build_is_fresh_unlocked(
                        source_dir,
                        build_dir,
                        source_inputs=None,
                        project_inputs=HELM_PROJECT_INPUTS,
                    )
                    consumer_entered.set()
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                failures.append(exc)

        publisher = Thread(target=publish)
        publisher.start()
        assert publisher_in_gap.wait(5)
        consumer = Thread(target=consume)
        consumer.start()
        assert not consumer_entered.wait(0.2)

        resume_publisher.set()
        publisher.join(5)
        consumer.join(5)
        assert not publisher.is_alive()
        assert not consumer.is_alive()
        assert failures == []
        assert observed == ["new-version"]

    def test_shared_consumer_blocks_publisher_until_tree_read_finishes(self, tmp_path):
        """A publisher cannot reach its first rename while CDK owns the tree."""
        import cli.stacks as stacks_module

        source_dir, build_dir = self._write_fresh_helm_asset(
            stacks_module,
            tmp_path,
            "old-version",
        )
        consumer_entered = Event()
        release_consumer = Event()
        publisher_acquired = Event()
        failures: list[BaseException] = []
        observed: list[str] = []

        def consume() -> None:
            try:
                with stacks_module.cdk_asset_consumer(tmp_path):
                    consumer_entered.set()
                    observed.append((build_dir / "handler.py").read_text(encoding="utf-8"))
                    if not release_consumer.wait(5):
                        raise TimeoutError("consumer was not released")
                    observed.append((build_dir / "handler.py").read_text(encoding="utf-8"))
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                failures.append(exc)

        def publish() -> None:
            try:
                with stacks_module._lambda_asset_lock(build_dir, exclusive=True):
                    publisher_acquired.set()
                    staging_dir = self._stage_helm_asset(
                        stacks_module,
                        source_dir,
                        build_dir,
                        "new-version",
                        update_source=False,
                    )
                    stacks_module._publish_staged_asset(staging_dir, build_dir)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                failures.append(exc)

        consumer = Thread(target=consume)
        consumer.start()
        assert consumer_entered.wait(5)
        publisher = Thread(target=publish)
        publisher.start()
        assert not publisher_acquired.wait(0.2)
        assert observed == ["old-version"]

        release_consumer.set()
        consumer.join(5)
        publisher.join(5)
        assert not consumer.is_alive()
        assert not publisher.is_alive()
        assert failures == []
        assert observed == ["old-version", "old-version"]
        assert (build_dir / "handler.py").read_text(encoding="utf-8") == "new-version"


@pytest.mark.skipif(os.name == "nt", reason="exercises POSIX flock semantics directly")
class TestAssetLockSharedFirst:
    """Fresh assets never contend: readers stay shared, and waits are bounded.

    Regression class for two observed incidents with one root cause — the
    publisher path took its exclusive lock *before* checking freshness:

    * every CI xdist worker serialised behind one exclusive lock at session
      start just to discover the composite action had already built the
      assets (the 190-267s "setup" stalls the faulthandler dump attributed to
      ``_prepare_lambda_asset``); and
    * a ``gco stacks destroy-all`` froze for 40 minutes inside ``flock``
      against two abandoned pytest sessions' session-long shared locks,
      silently, while merely re-validating an already-fresh asset.
    """

    @staticmethod
    def _hold_shared_lock(stacks_module, build_dir: Path):
        """Hold the asset's shared lock through an independent descriptor.

        Simulates another live process (a pytest session) rather than this
        thread: flock contention is per open file description, so a separate
        ``open()`` contends exactly like a foreign PID would.
        """
        lock_path = build_dir.with_name(f".{build_dir.name}.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+b")
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
        return handle

    def test_prepare_takes_no_exclusive_lock_when_fresh(self, tmp_path, monkeypatch):
        """A fresh asset is validated under a shared lock only.

        The foreign shared lock stays held throughout; before the fix this
        call blocked in the exclusive acquisition until the holder exited.
        The short timeout makes a regression fail in seconds instead of
        hanging the suite.
        """
        import cli.stacks as stacks_module

        monkeypatch.setenv("GCO_ASSET_LOCK_TIMEOUT_SECONDS", "2")
        source_dir, build_dir = TestCdkAssetConsumerLocking._write_fresh_helm_asset(
            stacks_module, tmp_path, "fresh-version"
        )
        holder = self._hold_shared_lock(stacks_module, build_dir)
        try:

            def forbidden_builder(staging_dir: Path) -> None:
                raise AssertionError("a fresh asset must not be rebuilt")

            assert (
                stacks_module._prepare_lambda_asset(
                    source_dir,
                    build_dir,
                    source_inputs=None,
                    display_name="helm-installer",
                    builder=forbidden_builder,
                    project_inputs=HELM_PROJECT_INPUTS,
                )
                is False
            )
        finally:
            holder.close()

    def test_stale_asset_still_escalates_and_rebuilds(self, tmp_path):
        """The shared-first check must not lose the publisher path."""
        import cli.stacks as stacks_module

        source_dir, build_dir = TestCdkAssetConsumerLocking._write_fresh_helm_asset(
            stacks_module, tmp_path, "old-version"
        )
        (source_dir / "handler.py").write_text("new-version", encoding="utf-8")

        def builder(staging_dir: Path) -> None:
            (staging_dir / "handler.py").write_text("new-version", encoding="utf-8")

        assert (
            stacks_module._prepare_lambda_asset(
                source_dir,
                build_dir,
                source_inputs=None,
                display_name="helm-installer",
                builder=builder,
                project_inputs=HELM_PROJECT_INPUTS,
            )
            is True
        )
        assert (build_dir / "handler.py").read_text(encoding="utf-8") == "new-version"

    def test_consumer_fast_path_skips_prepare_when_fresh(self, tmp_path):
        """With every asset fresh, the consumer never enters the publisher path."""
        import cli.stacks as stacks_module

        TestCdkAssetConsumerLocking._write_fresh_helm_asset(
            stacks_module, tmp_path, "fresh-version"
        )
        with (
            patch.object(
                stacks_module.asset_builds,
                "prepare_cdk_assets",
                side_effect=AssertionError("must not prepare"),
            ),
            stacks_module.cdk_asset_consumer(tmp_path),
        ):
            pass

    def test_contended_exclusive_wait_warns_and_times_out_actionably(
        self, tmp_path, monkeypatch, caplog
    ):
        """A blocked exclusive acquisition names the lock and bounds the wait.

        This is the destroy-vs-abandoned-pytest incident distilled: before,
        the wait was silent and indefinite; now the log names the lock file
        and the holder class immediately, and the deadline raises with the
        `lsof` breadcrumb and the env override.
        """
        import logging

        import cli.stacks as stacks_module

        monkeypatch.setenv("GCO_ASSET_LOCK_TIMEOUT_SECONDS", "0.3")
        _source_dir, build_dir = TestCdkAssetConsumerLocking._write_fresh_helm_asset(
            stacks_module, tmp_path, "fresh-version"
        )
        holder = self._hold_shared_lock(stacks_module, build_dir)
        try:
            with (
                caplog.at_level(logging.WARNING, logger="cli.stacks"),
                pytest.raises(TimeoutError, match="GCO_ASSET_LOCK_TIMEOUT_SECONDS"),
                stacks_module._lambda_asset_lock(build_dir, exclusive=True),
            ):
                pass  # pragma: no cover — acquisition must raise
        finally:
            holder.close()
        assert any(
            "asset lock" in record.message and str(build_dir.name) in record.getMessage()
            for record in caplog.records
        )

    def test_shared_acquisition_remains_concurrent(self, tmp_path, monkeypatch):
        """Two shared holders coexist; the fix must not serialise readers."""
        import cli.stacks as stacks_module

        monkeypatch.setenv("GCO_ASSET_LOCK_TIMEOUT_SECONDS", "2")
        _source_dir, build_dir = TestCdkAssetConsumerLocking._write_fresh_helm_asset(
            stacks_module, tmp_path, "fresh-version"
        )
        holder = self._hold_shared_lock(stacks_module, build_dir)
        try:
            with stacks_module._lambda_asset_lock(build_dir, exclusive=False):
                pass
        finally:
            holder.close()

    def test_waiting_publisher_stops_once_another_publish_is_fresh(self, tmp_path, monkeypatch):
        """A publisher queued behind another's rebuild does not starve.

        Several pytest workers start against a stale asset; one rebuilds it,
        and every worker that then sees it fresh holds a shared lock for its
        whole session (the lock held here for the whole test). A worker
        still waiting for the exclusive lock could only time out, failing
        every test on it. It must notice the published build and return.
        """
        import time

        import cli.stacks as stacks_module

        monkeypatch.setenv("GCO_ASSET_LOCK_TIMEOUT_SECONDS", "10")
        monkeypatch.setattr(stacks_module.assets, "_ASSET_PUBLISHED_RECHECK_SECONDS", 0.05)
        source_dir, build_dir = TestCdkAssetConsumerLocking._write_fresh_helm_asset(
            stacks_module, tmp_path, "old-version"
        )
        (source_dir / "handler.py").write_text("new-version", encoding="utf-8")
        failures: list[BaseException] = []

        def publish_elsewhere() -> None:
            try:
                time.sleep(0.3)
                staging_dir = TestCdkAssetConsumerLocking._stage_helm_asset(
                    stacks_module,
                    source_dir,
                    build_dir,
                    "new-version",
                    update_source=False,
                )
                stacks_module._publish_staged_asset(staging_dir, build_dir)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                failures.append(exc)

        def forbidden_builder(staging_dir: Path) -> None:
            raise AssertionError("the published build must be used, not rebuilt")

        holder = self._hold_shared_lock(stacks_module, build_dir)
        publisher = Thread(target=publish_elsewhere)
        try:
            publisher.start()
            started = time.monotonic()
            changed = stacks_module._prepare_lambda_asset(
                source_dir,
                build_dir,
                source_inputs=None,
                display_name="helm-installer",
                builder=forbidden_builder,
                project_inputs=HELM_PROJECT_INPUTS,
            )
            elapsed = time.monotonic() - started
        finally:
            publisher.join(5)
            holder.close()

        assert failures == []
        assert changed is False
        assert elapsed < 5
        assert (build_dir / "handler.py").read_text(encoding="utf-8") == "new-version"

    def test_waiting_publisher_still_times_out_when_nothing_is_published(
        self, tmp_path, monkeypatch
    ):
        """The re-checks keep the bounded wait: a stale asset still times out."""
        import cli.stacks as stacks_module

        monkeypatch.setenv("GCO_ASSET_LOCK_TIMEOUT_SECONDS", "0.5")
        monkeypatch.setattr(stacks_module.assets, "_ASSET_PUBLISHED_RECHECK_SECONDS", 0.05)
        source_dir, build_dir = TestCdkAssetConsumerLocking._write_fresh_helm_asset(
            stacks_module, tmp_path, "old-version"
        )
        (source_dir / "handler.py").write_text("new-version", encoding="utf-8")
        real_is_fresh = stacks_module._asset_build_is_fresh_unlocked
        checks: list[Path] = []

        def counted_is_fresh(
            source: Path, build: Path, *, source_inputs, project_inputs, copied_files=()
        ):
            checks.append(build)
            return real_is_fresh(
                source,
                build,
                source_inputs=source_inputs,
                project_inputs=project_inputs,
                copied_files=copied_files,
            )

        def forbidden_builder(staging_dir: Path) -> None:
            raise AssertionError("no exclusive lock, so nothing may be built")

        holder = self._hold_shared_lock(stacks_module, build_dir)
        try:
            with (
                patch.object(
                    stacks_module.assets,
                    "_asset_build_is_fresh_unlocked",
                    side_effect=counted_is_fresh,
                ),
                pytest.raises(TimeoutError, match="GCO_ASSET_LOCK_TIMEOUT_SECONDS"),
            ):
                stacks_module._prepare_lambda_asset(
                    source_dir,
                    build_dir,
                    source_inputs=None,
                    display_name="helm-installer",
                    builder=forbidden_builder,
                    project_inputs=HELM_PROJECT_INPUTS,
                )
        finally:
            holder.close()

        # The shared check before the wait, then re-checks while waiting.
        assert len(checks) >= 3
        assert set(checks) == {build_dir}

    def test_published_check_reads_nothing_while_a_publish_holds_the_lock(
        self, tmp_path, monkeypatch
    ):
        """A publisher mid-rename holds the exclusive lock: that is "not yet"."""
        import fcntl

        import cli.stacks as stacks_module

        monkeypatch.setattr(stacks_module.assets, "_ASSET_PUBLISHED_RECHECK_SECONDS", 0.0)
        source_dir, build_dir = TestCdkAssetConsumerLocking._write_fresh_helm_asset(
            stacks_module, tmp_path, "fresh-version"
        )
        published = stacks_module._published_while_waiting(
            source_dir, build_dir, source_inputs=None, project_inputs=HELM_PROJECT_INPUTS
        )
        lock_path = build_dir.with_name(f".{build_dir.name}.lock")
        with lock_path.open("a+b") as publisher_lock:
            fcntl.flock(publisher_lock.fileno(), fcntl.LOCK_EX)
            with patch.object(
                stacks_module.assets,
                "_asset_build_is_fresh_unlocked",
                side_effect=AssertionError("must not read during a publish"),
            ):
                assert published() is False

        assert published() is True


class TestStackInfo:
    """Tests for StackInfo dataclass."""

    def test_stack_info_creation(self):
        """Test creating StackInfo."""
        from datetime import UTC, datetime

        from cli.stacks import StackInfo

        info = StackInfo(
            name="test-stack",
            status="CREATE_COMPLETE",
            region="us-east-1",
            created_time=datetime(2024, 1, 1, 10, 0, 0, tzinfo=UTC),
        )

        assert info.name == "test-stack"
        assert info.status == "CREATE_COMPLETE"
        assert info.region == "us-east-1"

    def test_stack_info_to_dict(self):
        """Test StackInfo to_dict method."""
        from datetime import UTC, datetime

        from cli.stacks import StackInfo

        info = StackInfo(
            name="test-stack",
            status="CREATE_COMPLETE",
            region="us-east-1",
            created_time=datetime(2024, 1, 1, 10, 0, 0, tzinfo=UTC),
            outputs={"OutputKey": "OutputValue"},
            tags={"Environment": "test"},
        )

        result = info.to_dict()
        assert result["name"] == "test-stack"
        assert result["status"] == "CREATE_COMPLETE"
        assert result["outputs"] == {"OutputKey": "OutputValue"}
        assert result["tags"] == {"Environment": "test"}
        assert "2024-01-01" in result["created_time"]

    def test_stack_info_defaults(self):
        """Test StackInfo default values."""
        from cli.stacks import StackInfo

        info = StackInfo(
            name="test-stack",
            status="PENDING",
            region="us-west-2",
        )

        assert info.created_time is None
        assert info.updated_time is None
        assert info.outputs == {}
        assert info.tags == {}


class TestFsxConfig:
    """Tests for FSx configuration functions."""

    def test_get_fsx_config(self):
        """Test getting FSx config from cdk.json."""
        from cli.stacks import get_fsx_config

        with tempfile.TemporaryDirectory() as tmpdir:
            cdk_path = Path(tmpdir) / "cdk.json"
            cdk_config = {
                "context": {
                    "fsx_lustre": {
                        "enabled": True,
                        "storage_capacity_gib": 2400,
                    }
                }
            }
            cdk_path.write_text(json.dumps(cdk_config))

            with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=cdk_path):
                result = get_fsx_config()
                assert result["enabled"] is True
                assert result["storage_capacity_gib"] == 2400

    def test_get_fsx_config_defaults(self):
        """Test getting FSx config with defaults when not configured."""
        from cli.stacks import get_fsx_config

        with tempfile.TemporaryDirectory() as tmpdir:
            cdk_path = Path(tmpdir) / "cdk.json"
            cdk_config = {"context": {}}
            cdk_path.write_text(json.dumps(cdk_config))

            with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=cdk_path):
                result = get_fsx_config()
                assert result["enabled"] is False
                assert result["storage_capacity_gib"] == 1200

    def test_get_fsx_config_no_cdk_json(self):
        """Test error when cdk.json not found."""
        from cli.stacks import get_fsx_config

        with (
            patch("cli.stacks.feature_toggles._find_cdk_json", return_value=None),
            pytest.raises(RuntimeError, match=re.escape("cdk.json not found")),
        ):
            get_fsx_config()

    def test_update_fsx_config_enable(self):
        """Test enabling FSx in cdk.json."""
        from cli.stacks import update_fsx_config

        with tempfile.TemporaryDirectory() as tmpdir:
            cdk_path = Path(tmpdir) / "cdk.json"
            cdk_config = {"context": {"fsx_lustre": {"enabled": False}}}
            cdk_path.write_text(json.dumps(cdk_config))

            with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=cdk_path):
                update_fsx_config({"enabled": True, "storage_capacity_gib": 2400})

            # Verify the file was updated
            with open(cdk_path, encoding="utf-8") as f:
                result = json.load(f)
            assert result["context"]["fsx_lustre"]["enabled"] is True
            assert result["context"]["fsx_lustre"]["storage_capacity_gib"] == 2400

    def test_update_fsx_config_disable(self):
        """Test disabling FSx in cdk.json."""
        from cli.stacks import update_fsx_config

        with tempfile.TemporaryDirectory() as tmpdir:
            cdk_path = Path(tmpdir) / "cdk.json"
            cdk_config = {"context": {"fsx_lustre": {"enabled": True}}}
            cdk_path.write_text(json.dumps(cdk_config))

            with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=cdk_path):
                update_fsx_config({"enabled": False})

            with open(cdk_path, encoding="utf-8") as f:
                result = json.load(f)
            assert result["context"]["fsx_lustre"]["enabled"] is False

    def test_update_fsx_config_creates_section(self):
        """Test that update creates fsx_lustre section if missing."""
        from cli.stacks import update_fsx_config

        with tempfile.TemporaryDirectory() as tmpdir:
            cdk_path = Path(tmpdir) / "cdk.json"
            cdk_config = {"context": {}}
            cdk_path.write_text(json.dumps(cdk_config))

            with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=cdk_path):
                update_fsx_config({"enabled": True})

            with open(cdk_path, encoding="utf-8") as f:
                result = json.load(f)
            assert "fsx_lustre" in result["context"]
            assert result["context"]["fsx_lustre"]["enabled"] is True

    def test_update_fsx_config_no_cdk_json(self):
        """Test error when cdk.json not found for update."""
        from cli.stacks import update_fsx_config

        with (
            patch("cli.stacks.feature_toggles._find_cdk_json", return_value=None),
            pytest.raises(RuntimeError, match=re.escape("cdk.json not found")),
        ):
            update_fsx_config({"enabled": True})

    def test_get_fsx_config_per_region(self):
        """Test getting FSx config for a specific region."""
        from cli.stacks import get_fsx_config

        with tempfile.TemporaryDirectory() as tmpdir:
            cdk_path = Path(tmpdir) / "cdk.json"
            cdk_config = {
                "context": {
                    "fsx_lustre": {"enabled": False, "storage_capacity_gib": 1200},
                    "fsx_lustre_regions": {
                        "us-east-1": {"enabled": True, "storage_capacity_gib": 2400}
                    },
                }
            }
            cdk_path.write_text(json.dumps(cdk_config))

            with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=cdk_path):
                # Global config
                global_config = get_fsx_config()
                assert global_config["enabled"] is False
                assert global_config["storage_capacity_gib"] == 1200

                # Region-specific config
                region_config = get_fsx_config("us-east-1")
                assert region_config["enabled"] is True
                assert region_config["storage_capacity_gib"] == 2400
                assert region_config["is_region_specific"] is True

                # Non-configured region falls back to global
                other_config = get_fsx_config("us-west-2")
                assert other_config["enabled"] is False
                assert other_config["is_region_specific"] is False

    def test_update_fsx_config_per_region(self):
        """Test updating FSx config for a specific region."""
        from cli.stacks import update_fsx_config

        with tempfile.TemporaryDirectory() as tmpdir:
            cdk_path = Path(tmpdir) / "cdk.json"
            cdk_config = {"context": {"fsx_lustre": {"enabled": False}}}
            cdk_path.write_text(json.dumps(cdk_config))

            with patch("cli.stacks.feature_toggles._find_cdk_json", return_value=cdk_path):
                # Enable for specific region
                update_fsx_config({"enabled": True, "storage_capacity_gib": 2400}, "us-east-1")

            with open(cdk_path, encoding="utf-8") as f:
                result = json.load(f)

            # Global should be unchanged
            assert result["context"]["fsx_lustre"]["enabled"] is False
            # Region-specific should be set
            assert result["context"]["fsx_lustre_regions"]["us-east-1"]["enabled"] is True
            assert (
                result["context"]["fsx_lustre_regions"]["us-east-1"]["storage_capacity_gib"] == 2400
            )


class TestFindCdkJson:
    """Tests for _find_cdk_json function."""

    def test_find_cdk_json_in_current_dir(self):
        """Test finding cdk.json in current directory."""
        from cli.stacks import _find_cdk_json

        with tempfile.TemporaryDirectory() as tmpdir:
            cdk_path = Path(tmpdir) / "cdk.json"
            cdk_path.write_text("{}")

            with patch("pathlib.Path.cwd", return_value=Path(tmpdir)):
                result = _find_cdk_json()
                assert result == cdk_path

    def test_a_cdk_json_in_a_parent_dir_is_not_read(self):
        """Only the working directory's counts; gco refuses below a checkout's root."""
        from cli.stacks import _find_cdk_json

        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "cdk.json").write_text("{}")
            subdir = Path(tmpdir) / "subdir"
            subdir.mkdir()

            with patch("pathlib.Path.cwd", return_value=subdir):
                assert _find_cdk_json() is None

    def test_find_cdk_json_not_found(self):
        """Test when cdk.json is not found."""
        from cli.stacks import _find_cdk_json

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch("pathlib.Path.cwd", return_value=Path(tmpdir)),
        ):
            result = _find_cdk_json()
            assert result is None


class TestStackManagerOperations:
    """Tests for StackManager operations."""

    @pytest.fixture(autouse=True)
    def isolate_named_deploy_boundaries(self):
        """Stub AWS-facing preflight boundaries outside these argv/result tests."""
        from cli.stacks import StackManager

        with (
            patch.object(StackManager, "_get_deploy_region", return_value="us-east-1"),
            patch.object(StackManager, "ensure_bootstrapped", return_value=True),
            patch.object(StackManager, "_check_and_fix_stuck_stack"),
            patch.object(StackManager, "_mirror_images_if_enabled"),
            patch.object(StackManager, "_get_stack_status", return_value=None),
            patch.object(StackManager, "_diagnose_deploy_failure"),
        ):
            yield

    def test_get_python_path_includes_site_packages(self):
        """Test that _get_python_path includes site-packages directories."""
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager(config)

        python_path = manager._get_python_path()

        # Should be a non-empty string with path separators
        assert python_path
        assert isinstance(python_path, str)
        # Should contain at least one path
        paths = python_path.split(os.pathsep)
        assert len(paths) >= 1

    def test_get_python_path_includes_project_root(self):
        """Test that _get_python_path includes the project root for editable installs."""
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager(config)

        python_path = manager._get_python_path()
        paths = python_path.split(os.pathsep)

        # Should include paths (site-packages or project root for editable installs)
        assert any(p for p in paths if p)

    def test_run_cdk_sets_pythonpath(self):
        """Test that _run_cdk sets PYTHONPATH in the Popen environment."""
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager(config)
        manager._cdk_path = "cdk"
        process = _FakePopenProcess(stdout="", stderr="")

        with (
            patch.object(manager, "_ensure_cdk_toolchain"),
            patch.object(manager, "_ensure_lambda_build") as mock_prepare,
            patch("cli.stacks.cdk_cli.subprocess.Popen", return_value=process) as mock_popen,
        ):
            result = manager._run_cdk(["list"], capture_output=True)

        assert result.returncode == 0
        assert mock_popen.call_args.args[0] == ["cdk", "list"]
        call_kwargs = mock_popen.call_args.kwargs
        assert call_kwargs["cwd"] == manager.project_root
        assert call_kwargs["stdout"] is subprocess.PIPE
        assert call_kwargs["stderr"] is subprocess.PIPE
        assert call_kwargs["text"] is True
        assert call_kwargs["start_new_session"] is (os.name == "posix")
        assert "PYTHONPATH" in call_kwargs["env"]
        assert call_kwargs["env"]["PYTHONPATH"]
        assert process.communicate_timeouts == [None]
        mock_prepare.assert_called_once_with()

    def test_run_cdk_treats_a_path_with_spaces_as_one_executable(self):
        """CDK executable paths are argv entries, not shell command strings."""
        from cli.stacks import StackManager

        manager = StackManager(MagicMock())
        manager._cdk_path = "/Applications/CDK Tools/bin/cdk"
        process = _FakePopenProcess(stdout="", stderr="")
        with (
            patch.object(manager, "_ensure_cdk_toolchain"),
            patch.object(manager, "_ensure_lambda_build"),
            patch("cli.stacks.cdk_cli.subprocess.Popen", return_value=process) as mock_popen,
        ):
            manager._run_cdk(["list"], capture_output=True)

        assert mock_popen.call_args.args[0] == [
            "/Applications/CDK Tools/bin/cdk",
            "list",
        ]
        assert process.communicate_timeouts == [None]

    def test_extra_cdk_context_applies_to_every_app_evaluating_command(self):
        """Registered context pairs ride deploy, destroy, AND list identically.

        The live-validation harness force-enables optional schedulers through
        this seam; if `cdk list` synthesized a different graph than `cdk
        deploy`, the orchestrators' stack discovery and the deployed stacks
        could disagree.
        """
        from cli.stacks import StackManager

        manager = StackManager(MagicMock())
        manager._cdk_path = "cdk"
        manager.set_extra_cdk_context({"helm_enabled_overrides": "slurm,yunikorn"})
        for subcommand in (["list"], ["deploy", "gco-us-east-1"], ["destroy", "gco-us-east-1"]):
            process = _FakePopenProcess(stdout="", stderr="")
            with (
                patch.object(manager, "_ensure_cdk_toolchain"),
                patch.object(manager, "_ensure_lambda_build"),
                patch("cli.stacks.cdk_cli.subprocess.Popen", return_value=process) as mock_popen,
            ):
                manager._run_cdk(subcommand, capture_output=True)
            argv = mock_popen.call_args.args[0]
            assert argv[: 1 + len(subcommand)] == ["cdk", *subcommand]
            index = argv.index("--context")
            assert argv[index + 1] == "helm_enabled_overrides=slurm,yunikorn"

    def test_cdk_environment_reaches_only_the_cdk_children(self, monkeypatch):
        """``set_cdk_environment`` overlays the CDK child's environment, not this process's."""
        from cli.stacks import StackManager

        monkeypatch.setenv("TMPDIR", "/tmp/process")
        manager = StackManager(MagicMock())
        manager._cdk_path = "cdk"
        manager.set_cdk_environment({"TMPDIR": "/tmp/run-scratch", "CDK_DEBUG": 1})
        process = _FakePopenProcess(stdout="", stderr="")
        with (
            patch.object(manager, "_ensure_cdk_toolchain"),
            patch.object(manager, "_ensure_lambda_build"),
            patch("cli.stacks.cdk_cli.subprocess.Popen", return_value=process) as mock_popen,
        ):
            manager._run_cdk(["list"], capture_output=True, env={"CDK_DEBUG": "0"})
        child_env = mock_popen.call_args.kwargs["env"]
        assert child_env["TMPDIR"] == "/tmp/run-scratch"
        # An explicit per-call env still wins over the registered overlay.
        assert child_env["CDK_DEBUG"] == "0"
        assert os.environ["TMPDIR"] == "/tmp/process"
        # Clearing the overlay restores the inherited value for later children.
        manager.set_cdk_environment({})
        with (
            patch.object(manager, "_ensure_cdk_toolchain"),
            patch.object(manager, "_ensure_lambda_build"),
            patch("cli.stacks.cdk_cli.subprocess.Popen", return_value=process) as mock_popen,
        ):
            manager._run_cdk(["list"], capture_output=True)
        assert mock_popen.call_args.kwargs["env"]["TMPDIR"] == "/tmp/process"
        for bad in ({"": "x"}, {"A=B": "x"}, {"A\0": "x"}, {"A": "x\0y"}):
            with pytest.raises(ValueError, match="Invalid CDK environment variable"):
                manager.set_cdk_environment(bad)

    def test_extra_cdk_context_never_touches_non_app_commands(self):
        """Non-synthesizing commands (e.g. bootstrap) stay unmodified."""
        from cli.stacks import StackManager

        manager = StackManager(MagicMock())
        manager._cdk_path = "cdk"
        manager.set_extra_cdk_context({"helm_enabled_overrides": "slurm"})
        process = _FakePopenProcess(stdout="", stderr="")
        with (
            patch.object(manager, "_ensure_cdk_toolchain"),
            patch.object(manager, "_ensure_lambda_build"),
            patch("cli.stacks.cdk_cli.subprocess.Popen", return_value=process) as mock_popen,
        ):
            manager._run_cdk(["bootstrap"], capture_output=True)
        assert "--context" not in mock_popen.call_args.args[0]

    def test_extra_cdk_context_rejects_unroundtrippable_keys(self):
        """Keys that cannot survive the CDK CLI's key=value form are refused."""
        from cli.stacks import StackManager

        manager = StackManager(MagicMock())
        with pytest.raises(ValueError, match="Invalid CDK context key"):
            manager.set_extra_cdk_context({"bad=key": "value"})
        with pytest.raises(ValueError, match="Invalid CDK context key"):
            manager.set_extra_cdk_context({"": "value"})

    @pytest.mark.parametrize(
        "command",
        [["list"], ["synth"], ["diff"], ["deploy"], ["destroy"]],
    )
    def test_run_cdk_prepares_assets_for_app_commands(self, command):
        """Every CDK subcommand that evaluates app.py prepares ignored assets."""
        from cli.stacks import StackManager

        manager = StackManager(MagicMock())
        manager._cdk_path = "cdk"
        process = _FakePopenProcess(stdout="", stderr="")
        with (
            patch.object(manager, "_ensure_cdk_toolchain"),
            patch.object(manager, "_ensure_lambda_build") as mock_prepare,
            patch("cli.stacks.cdk_cli.subprocess.Popen", return_value=process) as mock_popen,
        ):
            manager._run_cdk(command, capture_output=True)

        mock_prepare.assert_called_once_with()
        mock_popen.assert_called_once()
        assert process.communicate_timeouts == [None]

    def test_deploy_prepares_assets_once_per_stack(self):
        """deploy() prepares the assets itself; its CDK run must not hash them again."""
        from cli.stacks import StackManager

        manager = StackManager(MagicMock())
        manager._cdk_path = "cdk"
        process = _FakePopenProcess(stdout="", stderr="")
        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(manager, "ensure_asset_sources_readable"),
            patch.object(manager, "_sync_lambda_sources"),
            patch.object(manager, "_check_and_fix_stuck_stack"),
            patch.object(manager, "ensure_bootstrapped", return_value=True),
            patch.object(manager, "_get_stack_status", return_value="UPDATE_COMPLETE"),
            patch.object(manager, "_ensure_cdk_toolchain"),
            patch.object(manager, "_ensure_lambda_build") as mock_prepare,
            patch("cli.stacks.cdk_cli.subprocess.Popen", return_value=process) as mock_popen,
        ):
            assert manager.deploy("gco-global", require_approval=False) is True

        mock_prepare.assert_called_once_with()
        assert mock_popen.call_args.args[0][:3] == ["cdk", "deploy", "gco-global"]

    @pytest.mark.parametrize("method", ["synth", "diff"])
    def test_synth_and_diff_prepare_assets_once(self, method):
        """synth()/diff() prepare the assets themselves; their CDK run must not hash them again."""
        from cli.stacks import StackManager

        manager = StackManager(MagicMock())
        manager._cdk_path = "cdk"
        process = _FakePopenProcess(stdout="out", stderr="")
        with (
            patch.object(manager, "_ensure_cdk_toolchain"),
            patch.object(manager, "_ensure_lambda_build") as mock_prepare,
            patch("cli.stacks.cdk_cli.subprocess.Popen", return_value=process) as mock_popen,
        ):
            assert getattr(manager, method)("gco-global") == "out"

        mock_prepare.assert_called_once_with()
        assert mock_popen.call_args.args[0][1] == method

    def test_list_stacks(self):
        """Test listing CDK stacks."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout="stack1\nstack2\nstack3\n", stderr=""
            )

            manager = StackManager(config)
            stacks = manager.list_stacks()

            assert stacks == ["stack1", "stack2", "stack3"]
            # Under CI=true the CDK CLI writes its warnings to stdout, where
            # they would parse as stack names; the listing pins logs to stderr.
            mock_run.assert_called_once_with(["list", "--no-ci"], capture_output=True)

    def test_a_set_stack_list_answers_without_cdk(self):
        """The upgrade harness names the stacks gco upgrade deploys; None restores cdk list."""
        from cli.stacks import StackManager

        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="from-cdk\n", stderr="")
            manager = StackManager(MagicMock())
            manager.set_stack_list(("gco-global", "gco-us-east-1"))
            listed = manager.list_stacks()
            assert listed == ["gco-global", "gco-us-east-1"]
            listed.append("changed")
            assert manager.list_stacks() == ["gco-global", "gco-us-east-1"]
            mock_run.assert_not_called()
            manager.set_stack_list(None)
            assert manager.list_stacks() == ["from-cdk"]

    @pytest.mark.parametrize(
        "stray",
        [
            "  Building helm-installer Lambda package...",
            "helm-installer Lambda package built successfully",
            "Stage/gco-us-east-1",
            "x" * 129,
        ],
    )
    def test_list_stacks_refuses_a_line_that_is_no_stack_name(self, stray):
        """The CDK app shares cdk list's stdout; a line it printed is no stack to act on."""
        from cli.stacks import StackManager

        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0, stdout=f"gco-global\n{stray}\ngco-us-east-1\n", stderr=""
            )
            with pytest.raises(RuntimeError, match="not CloudFormation stack names") as refused:
                StackManager(MagicMock()).list_stacks()
        assert repr(stray.strip()) in str(refused.value)
        assert "gco-global" not in str(refused.value)

    def test_list_stacks_takes_names_of_any_valid_length(self):
        from cli.stacks import StackManager

        longest = "g" + "-" * 126 + "1"
        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=f"a\n{longest}\n", stderr="")
            assert StackManager(MagicMock()).list_stacks() == ["a", longest]

    def test_list_stacks_error(self):
        """Test error handling when listing stacks fails."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=1, stdout="", stderr="Error listing stacks"
            )

            manager = StackManager(config)

            with pytest.raises(RuntimeError, match="Failed to list stacks"):
                manager.list_stacks()

    def test_synth(self):
        """Test CDK synth."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="Synthesized", stderr="")

            manager = StackManager(config)
            result = manager.synth("test-stack")

            assert "Synthesized" in result

    def test_synth_error(self):
        """Test error handling when synth fails."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="Synth failed")

            manager = StackManager(config)

            with pytest.raises(RuntimeError, match="CDK synth failed"):
                manager.synth("test-stack")

    def test_diff(self):
        """Test CDK diff."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="Stack differences", stderr="")

            manager = StackManager(config)
            result = manager.diff("test-stack")

            assert "Stack differences" in result

    def test_deploy_success(self):
        """Test successful deployment."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "_run_cdk") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.deploy("test-stack", require_approval=False)

            assert result is True

    def test_deploy_no_runtime(self):
        """Test deployment fails without container runtime."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch("cli.stacks.deploy._detect_container_runtime", return_value=None):
            manager = StackManager(config)

            with pytest.raises(RuntimeError, match="container runtime"):
                manager.deploy("test-stack")

    def test_deploy_failure(self):
        """Test deployment failure."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_get_stack_status", return_value=None),
            patch.object(StackManager, "_diagnose_deploy_failure"),
        ):
            mock_run.return_value = MagicMock(returncode=1)

            manager = StackManager(config)
            result = manager.deploy("test-stack", require_approval=False)

            assert result is False

    def test_destroy_success(self):
        """Test successful stack destruction."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.destroy("test-stack", force=True)

            assert result is True

    def test_bootstrap_success(self):
        """Test successful CDK bootstrap."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.bootstrap(account="123456789012", region="us-east-1")

            assert result is True


class TestCdkCliMismatchHint:
    """A CDK CLI older than the CDK library fails every command that synthesizes.

    The CLI's own message ends at "Please upgrade the CLI to the latest
    version"; the hint names the CLI gco ran, the version the library needs,
    and how to get the one package-lock.json pins.
    """

    _MISMATCH = (
        "This CDK CLI is not compatible with the CDK library used by your application. "
        "Please upgrade the CLI to the latest version.\n(Cloud assembly schema version "
        "mismatch: Maximum schema version supported is 54.x.x, but found 55.0.0. You need "
        "at least CLI version 2.1147.0 to read this manifest.)\n"
    )

    def _run(self, command, *, process, cdk_path="/usr/local/bin/cdk", capture_output=True):
        from cli.stacks import StackManager

        manager = StackManager(MagicMock())
        manager._cdk_path = cdk_path
        with (
            patch.object(manager, "_ensure_cdk_toolchain"),
            patch.object(manager, "_ensure_lambda_build"),
            patch("cli.stacks.cdk_cli.subprocess.Popen", return_value=process),
        ):
            result = manager._run_cdk(command, capture_output=capture_output)
        return manager, result

    def test_a_captured_schema_mismatch_names_the_cli_and_the_pinned_one(self):
        process = _FakePopenProcess(returncode=1, stdout="", stderr=self._MISMATCH)
        with (
            patch("cli.stacks.StackManager._cdk_cli_version", return_value="2.1130.0") as version,
            patch("cli.stacks.cdk_cli._cdk_library_minimum_cli_version", return_value="2.1147.0"),
        ):
            _manager, result = self._run(["list"], process=process)

        assert result.returncode == 1
        assert result.stderr.startswith(self._MISMATCH.rstrip())
        assert (
            "\n\nLikely cause: the CDK CLI is older than the CDK library app.py synthesizes "
            "with: gco ran /usr/local/bin/cdk (2.1130.0), and the CDK library needs CLI "
            "2.1147.0 or later."
        ) in result.stderr
        assert "Run 'npm ci --ignore-scripts --no-audit --no-fund' at the project root" in (
            result.stderr
        )
        # A CLI from PATH: the locked one would win once installed.
        assert "'npm install --global aws-cdk@2.1147.0' upgrades the one on PATH" in (result.stderr)
        assert "./scripts/install-cli-container.sh" in result.stderr
        assert version.call_args.args[0] == "/usr/local/bin/cdk"
        assert version.call_args.args[1]["PYTHONPATH"]

    def test_a_captured_mismatch_is_explained_without_versions(self):
        process = _FakePopenProcess(returncode=1, stdout=self._MISMATCH, stderr="")
        with (
            patch("cli.stacks.StackManager._cdk_cli_version", return_value=None),
            patch("cli.stacks.cdk_cli._cdk_library_minimum_cli_version", return_value=None),
        ):
            _manager, result = self._run(["synth"], process=process)

        assert "gco ran /usr/local/bin/cdk. Run 'npm ci" in result.stderr
        assert "aws-cdk@latest" in result.stderr

    def test_another_captured_failure_is_left_alone(self):
        process = _FakePopenProcess(returncode=1, stdout="", stderr="ImportError: no module")
        with patch("cli.stacks.StackManager._cdk_cli_version") as version:
            _manager, result = self._run(["list"], process=process)

        assert result.stderr == "ImportError: no module"
        version.assert_not_called()

    def test_a_streamed_failure_from_an_older_locked_cli_prints_the_hint(self, capsys):
        from cli.stacks import StackManager

        local_cli = str(StackManager(MagicMock()).project_root / "node_modules" / ".bin" / "cdk")
        with (
            patch("cli.stacks.StackManager._cdk_cli_version", return_value="2.1130.0"),
            patch("cli.stacks.cdk_cli._cdk_library_minimum_cli_version", return_value="2.1147.0"),
        ):
            _manager, result = self._run(
                ["deploy", "gco-us-east-1"],
                process=_FakePopenProcess(returncode=1),
                cdk_path=local_cli,
                capture_output=False,
            )

        out = capsys.readouterr().out
        assert result.returncode == 1
        assert "  Likely cause: the CDK CLI is older than the CDK library app.py " in out
        assert f"gco ran {local_cli} (2.1130.0)" in out
        assert "npm install --global" not in out

    @pytest.mark.parametrize(
        ("cli_version", "minimum"),
        [
            ("2.1147.0", "2.1147.0"),
            ("2.1149.0", "2.1147.0"),
            ("2.1130.0", None),
            ("2.1130.0", "unparseable"),
        ],
    )
    def test_a_streamed_failure_without_an_older_cli_prints_nothing(
        self, capsys, cli_version, minimum
    ):
        with (
            patch("cli.stacks.StackManager._cdk_cli_version", return_value=cli_version),
            patch("cli.stacks.cdk_cli._cdk_library_minimum_cli_version", return_value=minimum),
        ):
            self._run(
                ["destroy", "gco-us-east-1"],
                process=_FakePopenProcess(returncode=1),
                capture_output=False,
            )

        assert "Likely cause" not in capsys.readouterr().out

    def test_a_streamed_failure_whose_cli_version_is_unknown_skips_the_library(self, capsys):
        with (
            patch("cli.stacks.StackManager._cdk_cli_version", return_value=None),
            patch("cli.stacks.cdk_cli._cdk_library_minimum_cli_version") as minimum,
        ):
            self._run(
                ["deploy", "gco-us-east-1"],
                process=_FakePopenProcess(returncode=1),
                capture_output=False,
            )

        minimum.assert_not_called()
        assert "Likely cause" not in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("command", "returncode"), [(["deploy", "gco-us-east-1"], 0), (["bootstrap"], 1)]
    )
    def test_a_success_or_a_command_that_does_not_synthesize_is_not_checked(
        self, command, returncode
    ):
        with patch("cli.stacks.StackManager._cdk_cli_mismatch_hint") as hint:
            self._run(command, process=_FakePopenProcess(returncode=returncode, stderr=""))

        hint.assert_not_called()

    # -- the version readers --------------------------------------------

    def test_reads_the_cli_version_from_cdk_version(self):
        from cli.stacks import StackManager

        completed = subprocess.CompletedProcess([], 0, stdout="2.1130.0 (build a7a40e0)\n")
        with patch("cli.stacks.cdk_cli.subprocess.run", return_value=completed) as run:
            assert StackManager._cdk_cli_version("/bin/cdk", {"PATH": "/bin"}) == "2.1130.0"

        assert run.call_args.args[0] == ["/bin/cdk", "--version"]
        assert run.call_args.kwargs == {
            "capture_output": True,
            "text": True,
            "env": {"PATH": "/bin"},
            "timeout": 60,
            "check": False,
        }

    @pytest.mark.parametrize(
        "outcome",
        [
            subprocess.CompletedProcess([], 1, stdout="2.1130.0 (build a7a40e0)\n"),
            subprocess.CompletedProcess([], 0, stdout=""),
            subprocess.CompletedProcess([], 0, stdout="cdk version unknown\n"),
            OSError("exec format error"),
            subprocess.TimeoutExpired(["cdk"], 60),
        ],
    )
    def test_an_unreadable_cli_version_is_none(self, outcome):
        from cli.stacks import StackManager

        kwargs = {"side_effect": outcome} if isinstance(outcome, Exception) else {}
        with patch("cli.stacks.cdk_cli.subprocess.run", return_value=outcome, **kwargs):
            assert StackManager._cdk_cli_version("/bin/cdk", {}) is None

    def test_reads_the_minimum_cli_version_from_the_library(self):
        from aws_cdk.cloud_assembly_schema import Manifest

        from cli.stacks import _cdk_library_minimum_cli_version

        with patch.object(Manifest, "cli_version", return_value="2.1147.0"):
            assert _cdk_library_minimum_cli_version() == "2.1147.0"
        with patch.object(Manifest, "cli_version", return_value=None):
            assert _cdk_library_minimum_cli_version() is None
        with patch.object(Manifest, "cli_version", side_effect=RuntimeError("jsii")):
            assert _cdk_library_minimum_cli_version() is None
        with patch.dict(sys.modules, {"aws_cdk.cloud_assembly_schema": None}):
            assert _cdk_library_minimum_cli_version() is None

    @pytest.mark.parametrize(
        ("version", "key"),
        [
            ("2.1147.0", (2, 1147, 0)),
            ("2.1147", None),
            ("v2.1147.0", None),
            ("2.x.0", None),
            ("", None),
        ],
    )
    def test_version_keys(self, version, key):
        from cli.stacks import _cdk_version_key

        assert _cdk_version_key(version) == key


class TestGetStackManager:
    """Tests for get_stack_manager factory function."""

    def test_get_stack_manager(self):
        """Test factory function returns StackManager."""
        from cli.stacks import StackManager, get_stack_manager

        config = MagicMock()
        manager = get_stack_manager(config)

        assert isinstance(manager, StackManager)
        assert manager.config == config


class TestStackDeploymentOrder:
    """Tests for stack deployment ordering functions."""

    def test_get_stack_deployment_order_global_first(self):
        """Test that global stacks are deployed before regional stacks."""
        from cli.stacks import get_stack_deployment_order

        stacks = [
            "gco-us-east-1",
            "gco-global",
            "gco-us-west-2",
            "gco-api-gateway",
            "gco-monitoring",
        ]

        result = get_stack_deployment_order(stacks)

        # Global stacks should come first in order
        assert result[0] == "gco-global"
        assert result[1] == "gco-api-gateway"
        assert result[2] == "gco-monitoring"
        # Regional stacks should come after, sorted alphabetically
        assert result[3] == "gco-us-east-1"
        assert result[4] == "gco-us-west-2"

    def test_get_stack_deployment_order_only_regional(self):
        """Test ordering with only regional stacks."""
        from cli.stacks import get_stack_deployment_order

        stacks = ["gco-us-west-2", "gco-eu-west-1", "gco-us-east-1"]

        result = get_stack_deployment_order(stacks)

        # Should be sorted alphabetically
        assert result == ["gco-eu-west-1", "gco-us-east-1", "gco-us-west-2"]

    def test_get_stack_deployment_order_only_global(self):
        """Test ordering with only global stacks."""
        from cli.stacks import get_stack_deployment_order

        stacks = ["gco-monitoring", "gco-global", "gco-api-gateway"]

        result = get_stack_deployment_order(stacks)

        assert result == ["gco-global", "gco-api-gateway", "gco-monitoring"]

    def test_get_stack_destroy_order_reverse(self):
        """Test that destroy order is reverse of deploy order."""
        from cli.stacks import get_stack_deployment_order, get_stack_destroy_order

        stacks = [
            "gco-us-east-1",
            "gco-global",
            "gco-api-gateway",
        ]

        deploy_order = get_stack_deployment_order(stacks)
        destroy_order = get_stack_destroy_order(stacks)

        assert destroy_order == list(reversed(deploy_order))

    def test_get_stack_destroy_order_uses_orchestrated_phases(self):
        """Preview order is monitoring, regional work, then global dependencies."""
        from cli.stacks import get_stack_destroy_order

        stacks = [
            "gco-us-east-1",
            "gco-global",
            "gco-us-west-2",
            "gco-api-gateway",
            "gco-monitoring",
        ]

        result = get_stack_destroy_order(stacks)

        assert result == [
            "gco-monitoring",
            "gco-us-west-2",
            "gco-us-east-1",
            "gco-api-gateway",
            "gco-global",
        ]

    def test_get_stack_destroy_order_keep_control_plane_lists_only_the_workload_tier(self):
        """Bridges then base regional stacks; monitoring and the globals are never listed."""
        from cli.stacks import get_stack_destroy_order

        stacks = [
            "gco-us-east-1",
            "gco-global",
            "gco-regional-api-us-east-1",
            "gco-us-west-2",
            "gco-api-gateway",
            "gco-monitoring",
        ]

        result = get_stack_destroy_order(stacks, keep_control_plane=True)

        assert result == ["gco-regional-api-us-east-1", "gco-us-west-2", "gco-us-east-1"]

    def test_analytics_stack_is_ordered_with_the_control_plane(self):
        """``<project>-analytics`` is a global-tier stack, never a base regional one.

        app.py makes the analytics stack depend on the global stack and the API
        Gateway stack on the analytics stack, so it deploys between the two and
        is destroyed between them. A keep-control-plane teardown (destroy-all
        --keep-control-plane, gco upgrade) must never list it: that would delete
        Studio home directories and Cognito users the operator was told survive.
        """
        from cli.stacks import get_stack_deployment_order, get_stack_destroy_order

        stacks = [
            "acme-us-east-1",
            "acme-analytics",
            "acme-global",
            "acme-regional-api-us-east-1",
            "acme-api-gateway",
            "acme-monitoring",
        ]

        assert get_stack_deployment_order(stacks, project_name="acme")[:3] == [
            "acme-global",
            "acme-analytics",
            "acme-api-gateway",
        ]
        assert get_stack_destroy_order(stacks, project_name="acme") == [
            "acme-monitoring",
            "acme-regional-api-us-east-1",
            "acme-us-east-1",
            "acme-api-gateway",
            "acme-analytics",
            "acme-global",
        ]
        assert get_stack_destroy_order(stacks, project_name="acme", keep_control_plane=True) == [
            "acme-regional-api-us-east-1",
            "acme-us-east-1",
        ]

    def test_deployment_order_non_gco_project(self):
        """#139: ordering is by suffix, so a non-``gco`` project orders
        identically. Regression for the hardcoded ``gco-*`` priority dict."""
        from cli.stacks import get_stack_deployment_order, get_stack_destroy_order

        stacks = [
            "acme-us-east-1",
            "acme-global",
            "acme-us-west-2",
            "acme-api-gateway",
            "acme-monitoring",
        ]

        deploy_order = get_stack_deployment_order(stacks)
        assert deploy_order == [
            "acme-global",
            "acme-api-gateway",
            "acme-monitoring",
            "acme-us-east-1",
            "acme-us-west-2",
        ]
        # Destroy uses the execution phases, not a naive reverse: monitoring
        # must release its regional dependencies before base stacks are removed.
        assert get_stack_destroy_order(stacks, project_name="acme") == [
            "acme-monitoring",
            "acme-us-west-2",
            "acme-us-east-1",
            "acme-api-gateway",
            "acme-global",
        ]


class TestStackManagerOrchestrated:
    """Tests for orchestrated deploy/destroy methods."""

    def test_deploy_orchestrated_success(self):
        """Test successful orchestrated deployment."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
        ):
            mock_list.return_value = ["gco-global", "gco-us-east-1"]
            mock_deploy.return_value = True

            manager = StackManager(config)
            success, successful, failed = manager.deploy_orchestrated(require_approval=False)

            assert success is True
            assert successful == ["gco-global", "gco-us-east-1"]
            assert failed == []
            assert mock_deploy.call_count == 2

    def test_deploy_orchestrated_orders_regional_bridges_after_base_stacks(self):
        """Sequential deploy never crosses the base-to-bridge dependency."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        stacks = [
            "gco-regional-api-us-west-2",
            "gco-monitoring",
            "gco-us-east-1",
            "gco-global",
            "gco-regional-api-us-east-1",
            "gco-us-west-2",
        ]
        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks", return_value=stacks),
            patch.object(StackManager, "deploy", return_value=True) as mock_deploy,
        ):
            manager = StackManager(config)
            success, _, failed = manager.deploy_orchestrated(require_approval=False)

        assert success is True
        assert failed == []
        assert [call.kwargs["stack_name"] for call in mock_deploy.call_args_list] == [
            "gco-global",
            "gco-us-east-1",
            "gco-us-west-2",
            "gco-regional-api-us-east-1",
            "gco-regional-api-us-west-2",
            "gco-monitoring",
        ]

    def test_deploy_orchestrated_deploys_analytics_between_global_and_api_gateway(self):
        """The analytics stack is a sequential global-tier deploy, not a regional one.

        As a "regional" stack it was deployed with --exclusively, in parallel
        with the regional stacks, and its route refresh redeployed the API
        Gateway stack that the regional stacks import from while they deployed.
        """
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        stacks = [
            "gco-us-east-1",
            "gco-analytics",
            "gco-global",
            "gco-regional-api-us-east-1",
            "gco-api-gateway",
            "gco-monitoring",
            "gco-us-west-2",
        ]
        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks", return_value=stacks),
            patch.object(StackManager, "deploy", return_value=True) as mock_deploy,
        ):
            manager = StackManager(config)
            success, _, failed = manager.deploy_orchestrated(require_approval=False, parallel=True)

        assert success is True
        assert failed == []
        calls = [
            (call.kwargs["stack_name"], call.kwargs.get("exclusively", False))
            for call in mock_deploy.call_args_list
        ]
        assert calls[:3] == [
            ("gco-global", False),
            ("gco-analytics", False),
            ("gco-api-gateway", False),
        ]
        assert [name for name, _ in calls].count("gco-analytics") == 1
        assert sorted(name for name, _ in calls[3:5]) == ["gco-us-east-1", "gco-us-west-2"]

    def test_destroy_orchestrated_orders_regional_bridges_before_base_stacks(self):
        """Sequential destroy releases bridge VPC imports before base teardown."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        stacks = [
            "gco-global",
            "gco-us-east-1",
            "gco-regional-api-us-east-1",
            "gco-monitoring",
        ]
        thread = MagicMock()
        with (
            patch.object(StackManager, "list_stacks", return_value=stacks),
            patch.object(StackManager, "cleanup_orphaned_bastions"),
            patch.object(StackManager, "_cleanup_backup_vault"),
            patch.object(StackManager, "_start_eks_sg_watchdog", return_value=thread),
            patch.object(StackManager, "_cleanup_eks_security_groups"),
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "destroy", return_value=True) as mock_destroy,
        ):
            manager = StackManager(config)
            success, _, failed = manager.destroy_orchestrated(force=True)

        assert success is True
        assert failed == []
        assert [call.kwargs["stack_name"] for call in mock_destroy.call_args_list] == [
            "gco-monitoring",
            "gco-regional-api-us-east-1",
            "gco-us-east-1",
            "gco-global",
        ]

    def test_deploy_orchestrated_stops_on_failure(self):
        """Test that orchestrated deployment stops on first failure."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-api-gateway",
                "gco-us-east-1",
            ]
            # First succeeds, second fails
            mock_deploy.side_effect = [True, False]

            manager = StackManager(config)
            success, successful, failed = manager.deploy_orchestrated(require_approval=False)

            assert success is False
            assert successful == ["gco-global"]
            assert failed == ["gco-api-gateway"]
            # Should stop after failure, not try third stack
            assert mock_deploy.call_count == 2

    def test_deploy_orchestrated_with_callbacks(self):
        """Test orchestrated deployment with callbacks."""
        from cli.stacks import StackManager

        config = MagicMock()
        started = []
        completed = []

        def on_start(name):
            started.append(name)

        def on_complete(name, success):
            completed.append((name, success))

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
        ):
            mock_list.return_value = ["gco-global", "gco-us-east-1"]
            mock_deploy.return_value = True

            manager = StackManager(config)
            manager.deploy_orchestrated(
                require_approval=False,
                on_stack_start=on_start,
                on_stack_complete=on_complete,
            )

            assert started == ["gco-global", "gco-us-east-1"]
            assert completed == [("gco-global", True), ("gco-us-east-1", True)]

    def test_deploy_orchestrated_uses_exclusively_for_regional_and_monitoring(self):
        """
        Phases 2 (regional) and 3 (monitoring) must pass ``exclusively=True``
        to ``deploy()``. Otherwise CDK re-synthesizes and re-evaluates the
        already-deployed global/api-gateway stacks on every phase, re-running
        their custom resources (notably the HelmInstallCharts convergence
        trigger) and adding
        minutes per phase for no actual change.

        Phase 1 (pre-regional globals) must NOT use ``exclusively`` so the
        first deploy from scratch still resolves and deploys dependencies.
        """
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
        ):
            # Full stack set: globals, regional, monitoring
            mock_list.return_value = [
                "gco-global",
                "gco-api-gateway",
                "gco-us-east-1",
                "gco-regional-api-us-east-1",
                "gco-monitoring",
            ]
            mock_deploy.return_value = True

            manager = StackManager(config)
            manager.deploy_orchestrated(require_approval=False)

        # Build a map of stack-name → exclusively kwarg for every deploy() call.
        exclusively_by_stack = {}
        for call in mock_deploy.call_args_list:
            kwargs = call.kwargs
            stack = kwargs.get("stack_name") or (call.args[0] if call.args else None)
            exclusively_by_stack[stack] = kwargs.get("exclusively", False)

        # Phase 1 globals: no --exclusively (they're the top of the dep tree).
        assert exclusively_by_stack.get("gco-global") is False
        assert exclusively_by_stack.get("gco-api-gateway") is False
        # Phase 2 regional and phase 3 regional API bridge: --exclusively.
        assert exclusively_by_stack.get("gco-us-east-1") is True
        assert exclusively_by_stack.get("gco-regional-api-us-east-1") is True
        # Phase 4 monitoring: uses --exclusively.
        assert exclusively_by_stack.get("gco-monitoring") is True

    def test_deploy_passes_exclusively_flag_to_cdk(self):
        """
        When ``exclusively=True``, the cdk deploy command must include
        ``--exclusively``. The StackManager.deploy() method is the boundary
        between phase orchestration and CDK — this test guards the one-line
        translation.
        """
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "_get_deploy_region", return_value="us-east-1"),
            patch.object(StackManager, "ensure_bootstrapped", return_value=True),
            patch.object(StackManager, "_ensure_lambda_build"),
            patch.object(StackManager, "_sync_lambda_sources"),
            patch.object(StackManager, "_check_and_fix_stuck_stack"),
            patch.object(StackManager, "_mirror_images_if_enabled"),
            patch.object(StackManager, "_get_stack_status", return_value="CREATE_COMPLETE"),
            patch.object(StackManager, "_run_cdk") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0)
            manager = StackManager(config)

            # With exclusively=True, the flag must appear in the command.
            manager.deploy(stack_name="gco-us-east-1", exclusively=True)
            assert "--exclusively" in mock_run.call_args.args[0]

            # Without it (default), the flag must NOT appear.
            mock_run.reset_mock()
            manager.deploy(stack_name="gco-us-east-1")
            assert "--exclusively" not in mock_run.call_args.args[0]

            # With all_stacks=True, --exclusively is meaningless and must be
            # suppressed even if the caller passes exclusively=True.
            mock_run.reset_mock()
            manager.deploy(all_stacks=True, exclusively=True)
            assert "--exclusively" not in mock_run.call_args.args[0]

    def test_destroy_orchestrated_success(self):
        """Test successful orchestrated destruction."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "destroy") as mock_destroy,
        ):
            mock_list.return_value = ["gco-global", "gco-us-east-1"]
            mock_destroy.return_value = True

            manager = StackManager(config)
            success, successful, failed = manager.destroy_orchestrated(force=True)

            assert success is True
            # Destroy order is reverse: regional first, then global
            assert successful == ["gco-us-east-1", "gco-global"]
            assert failed == []

    def test_destroy_orchestrated_failure_blocks_dependent_stacks(self):
        """A regional failure prevents dependent API and global teardown."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "destroy") as mock_destroy,
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-api-gateway",
                "gco-us-east-1",
            ]
            mock_destroy.return_value = False

            manager = StackManager(config)
            success, successful, failed = manager.destroy_orchestrated(force=True)

            assert success is False
            assert successful == []
            assert failed == ["gco-us-east-1"]
            mock_destroy.assert_called_once()
            assert mock_destroy.call_args.kwargs["stack_name"] == "gco-us-east-1"

    def test_destroy_orchestrated_with_callbacks(self):
        """Test orchestrated destruction with callbacks."""
        from cli.stacks import StackManager

        config = MagicMock()
        started = []
        completed = []

        def on_start(name):
            started.append(name)

        def on_complete(name, success):
            completed.append((name, success))

        with (
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "destroy") as mock_destroy,
        ):
            mock_list.return_value = ["gco-global", "gco-us-east-1"]
            mock_destroy.return_value = True

            manager = StackManager(config)
            manager.destroy_orchestrated(
                force=True,
                on_stack_start=on_start,
                on_stack_complete=on_complete,
            )

            # Destroy order is reverse
            assert started == ["gco-us-east-1", "gco-global"]
            assert completed == [("gco-us-east-1", True), ("gco-global", True)]


class TestParallelDeployment:
    """Tests for parallel stack deployment/destruction."""

    def test_deploy_orchestrated_parallel_regional_stacks(self):
        """Test parallel deployment of regional stacks."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
            patch("shutil.rmtree"),  # Mock cleanup
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-us-east-1",
                "gco-us-west-2",
                "gco-eu-west-1",
            ]
            mock_deploy.return_value = True

            manager = StackManager(config)
            success, successful, failed = manager.deploy_orchestrated(
                require_approval=False,
                parallel=True,
                max_workers=4,
            )

            assert success is True
            assert len(successful) == 4
            assert failed == []
            # Global stack should be deployed first
            assert "gco-global" in successful
            # All regional stacks should be deployed
            assert "gco-us-east-1" in successful
            assert "gco-us-west-2" in successful
            assert "gco-eu-west-1" in successful

    def test_deploy_parallel_scopes_bridge_phase_to_exact_project_name(self):
        """A project containing ``regional-api`` keeps bases out of the bridge phase."""
        from cli.stacks import StackManager

        project = "foo-regional-api-bar"
        config = MagicMock()
        config.project_name = project
        stacks = [
            f"{project}-global",
            f"{project}-us-east-1",
            f"{project}-us-west-2",
            f"{project}-regional-api-us-east-1",
            f"{project}-regional-api-us-west-2",
        ]
        batches: list[list[str]] = []

        def deploy_batch(*, stacks, **kwargs):
            del kwargs
            batches.append(list(stacks))
            return list(stacks), []

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks", return_value=stacks),
            patch.object(StackManager, "deploy", return_value=True),
            patch.object(StackManager, "_deploy_stacks_parallel", side_effect=deploy_batch),
        ):
            manager = StackManager(config)
            success, successful, failed = manager.deploy_orchestrated(
                require_approval=False,
                parallel=True,
                max_workers=2,
            )

        assert success is True
        assert failed == []
        assert batches == [
            [f"{project}-us-east-1", f"{project}-us-west-2"],
            [
                f"{project}-regional-api-us-east-1",
                f"{project}-regional-api-us-west-2",
            ],
        ]
        assert sorted(successful) == sorted(stacks)
        assert len(successful) == len(set(successful))

    def test_destroy_parallel_scopes_bridge_phase_to_exact_project_name(self):
        """Destroy separates exact bridge IDs before their matching base stacks."""
        from cli.stacks import StackManager

        project = "foo-regional-api-bar"
        config = MagicMock()
        config.project_name = project
        stacks = [
            f"{project}-global",
            f"{project}-us-east-1",
            f"{project}-us-west-2",
            f"{project}-regional-api-us-east-1",
            f"{project}-regional-api-us-west-2",
        ]
        batches: list[list[str]] = []

        def destroy_batch(*, stacks, **kwargs):
            del kwargs
            batches.append(list(stacks))
            return list(stacks), []

        thread = MagicMock()
        with (
            patch.object(StackManager, "list_stacks", return_value=stacks),
            patch.object(StackManager, "cleanup_orphaned_bastions"),
            patch.object(StackManager, "_cleanup_backup_vault"),
            patch.object(StackManager, "_start_eks_sg_watchdog", return_value=thread),
            patch.object(StackManager, "_cleanup_eks_security_groups"),
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "destroy", return_value=True),
            patch.object(StackManager, "_destroy_stacks_parallel", side_effect=destroy_batch),
        ):
            manager = StackManager(config)
            success, successful, failed = manager.destroy_orchestrated(
                force=True,
                parallel=True,
                max_workers=2,
            )

        assert success is True
        assert failed == []
        assert batches == [
            [
                f"{project}-regional-api-us-west-2",
                f"{project}-regional-api-us-east-1",
            ],
            [f"{project}-us-west-2", f"{project}-us-east-1"],
        ]
        assert sorted(successful) == sorted(stacks)
        assert len(successful) == len(set(successful))

    def test_deploy_orchestrated_parallel_with_failure(self):
        """Test parallel deployment handles failures correctly."""
        from cli.stacks import StackManager

        config = MagicMock()

        def deploy_side_effect(stack_name, **kwargs):
            # Fail one regional stack
            return stack_name != "gco-us-west-2"

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
            patch("shutil.rmtree"),
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-us-east-1",
                "gco-us-west-2",
            ]
            mock_deploy.side_effect = deploy_side_effect

            manager = StackManager(config)
            success, successful, failed = manager.deploy_orchestrated(
                require_approval=False,
                parallel=True,
                max_workers=2,
            )

            assert success is False
            assert "gco-global" in successful
            assert "gco-us-east-1" in successful
            assert "gco-us-west-2" in failed

    def test_deploy_orchestrated_parallel_global_failure_stops(self):
        """Test that global stack failure stops parallel deployment."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-us-east-1",
                "gco-us-west-2",
            ]
            # Global stack fails
            mock_deploy.return_value = False

            manager = StackManager(config)
            success, successful, failed = manager.deploy_orchestrated(
                require_approval=False,
                parallel=True,
            )

            assert success is False
            assert failed == ["gco-global"]
            # Regional stacks should not be attempted
            assert "gco-us-east-1" not in successful
            assert "gco-us-west-2" not in successful

    def test_destroy_orchestrated_parallel_regional_stacks(self):
        """Test parallel destruction of regional stacks."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "destroy") as mock_destroy,
            patch("shutil.rmtree"),
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-us-east-1",
                "gco-us-west-2",
                "gco-eu-west-1",
            ]
            mock_destroy.return_value = True

            manager = StackManager(config)
            success, successful, failed = manager.destroy_orchestrated(
                force=True,
                parallel=True,
                max_workers=4,
            )

            assert success is True
            assert len(successful) == 4
            assert failed == []

    def test_destroy_orchestrated_parallel_failure_blocks_global(self):
        """A parallel regional failure prevents dependent global teardown."""
        from cli.stacks import StackManager

        config = MagicMock()

        def destroy_side_effect(stack_name, **kwargs):
            return stack_name != "gco-us-west-2"

        with (
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "destroy") as mock_destroy,
            patch("shutil.rmtree"),
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-us-east-1",
                "gco-us-west-2",
            ]
            mock_destroy.side_effect = destroy_side_effect

            manager = StackManager(config)
            success, successful, failed = manager.destroy_orchestrated(
                force=True,
                parallel=True,
                max_workers=2,
            )

            assert success is False
            assert "gco-us-west-2" in failed
            assert "gco-us-east-1" in successful
            assert "gco-global" not in successful
            assert {call.kwargs["stack_name"] for call in mock_destroy.call_args_list} == {
                "gco-us-east-1",
                "gco-us-west-2",
            }

    def test_deploy_uses_separate_output_dirs_for_parallel(self):
        """Test that parallel deployment uses separate CDK output directories."""
        from cli.stacks import StackManager

        config = MagicMock()
        output_dirs_used = []

        def deploy_capture_output_dir(stack_name, output_dir=None, **kwargs):
            output_dirs_used.append((stack_name, output_dir))
            return True

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
            patch("shutil.rmtree"),
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-us-east-1",
                "gco-us-west-2",
            ]
            mock_deploy.side_effect = deploy_capture_output_dir

            manager = StackManager(config)
            manager.deploy_orchestrated(
                require_approval=False,
                parallel=True,
                max_workers=2,
            )

            # Global stack should not use custom output dir (sequential)
            global_calls = [c for c in output_dirs_used if c[0] == "gco-global"]
            assert len(global_calls) == 1
            assert global_calls[0][1] is None

            # Regional stacks should use custom output dirs (parallel)
            regional_calls = [c for c in output_dirs_used if c[0] != "gco-global"]
            for stack_name, output_dir in regional_calls:
                assert output_dir is not None
                assert stack_name in output_dir

    def test_deploy_orchestrated_single_regional_not_parallel(self):
        """Test that single regional stack doesn't use parallel mode."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
        ):
            mock_list.return_value = ["gco-global", "gco-us-east-1"]
            mock_deploy.return_value = True

            manager = StackManager(config)
            success, _successful, _failed = manager.deploy_orchestrated(
                require_approval=False,
                parallel=True,  # Even with parallel=True
            )

            assert success is True
            # With only 1 regional stack, should deploy sequentially
            # (no custom output_dir should be used)
            for call in mock_deploy.call_args_list:
                # Check that output_dir was not passed or is None
                kwargs = call[1] if len(call) > 1 else {}
                assert kwargs.get("output_dir") is None


# =============================================================================
# Additional coverage tests for cli/stacks/
# =============================================================================


class TestStackManagerContainerRuntimeExtended:
    """Extended tests for container runtime detection."""

    @pytest.fixture(autouse=True)
    def reset_runtime_cache(self):
        """Reset the container runtime cache before each test."""
        import cli.stacks as stacks_module

        stacks_module.deploy._container_runtime_probe = None
        yield
        stacks_module.deploy._container_runtime_probe = None

    def test_detect_container_runtime_docker(self):
        """Test container runtime detection finds docker."""
        from cli.stacks import _detect_container_runtime

        with (
            patch("cli._container_runtime.os.environ.get", return_value=None),
            patch("cli._container_runtime.shutil.which", return_value="/usr/bin/docker"),
            patch("cli._container_runtime.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0)
            runtime = _detect_container_runtime()
            assert runtime == "docker"

    def test_detect_container_runtime_finch(self):
        """Test container runtime detection falls back to finch."""
        from cli.stacks import _detect_container_runtime

        def which_side_effect(cmd):
            if cmd == "docker":
                return None
            elif cmd == "finch":
                return "/usr/local/bin/finch"
            return None

        with (
            patch("cli._container_runtime.os.environ.get", return_value=None),
            patch("cli._container_runtime.shutil.which", side_effect=which_side_effect),
            patch("cli._container_runtime.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0)
            runtime = _detect_container_runtime()
            assert runtime == "finch"

    def test_detect_container_runtime_from_env(self, monkeypatch):
        """Test container runtime uses CDK_DOCKER env var."""
        from cli.stacks import _detect_container_runtime

        monkeypatch.setenv("CDK_DOCKER", "podman")
        runtime = _detect_container_runtime()
        assert runtime == "podman"


class TestStackManagerDeploymentExtended:
    """Extended tests for stack deployment functionality."""

    def test_deploy_no_container_runtime(self, tmp_path):
        """Test deploy raises error when no container runtime found."""
        from cli.config import GCOConfig
        from cli.stacks import StackManager

        (tmp_path / "cdk.json").write_text('{"app": "python app.py"}')

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value=None),
            patch("cli.stacks.cdk_cli.subprocess.run") as mock_run,
            patch.object(StackManager, "_get_deploy_region", return_value="us-east-1"),
            patch.object(StackManager, "ensure_bootstrapped", return_value=True),
            patch.object(StackManager, "_check_and_fix_stuck_stack"),
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="/usr/bin/cdk")

            config = GCOConfig()
            manager = StackManager(config=config, project_root=tmp_path)

            with pytest.raises(RuntimeError, match="No container runtime"):
                manager.deploy("test-stack")


class TestStackManagerFsxConfigExtended:
    """Extended tests for FSx configuration."""

    def test_get_fsx_config_region_specific(self, tmp_path, monkeypatch):
        """Test get_fsx_config with region-specific override."""
        from cli.stacks import get_fsx_config

        cdk_json = tmp_path / "cdk.json"
        cdk_json.write_text(
            json.dumps(
                {
                    "context": {
                        "fsx_lustre": {"enabled": False, "storage_capacity_gib": 1200},
                        "fsx_lustre_regions": {
                            "us-east-1": {"enabled": True, "storage_capacity_gib": 2400}
                        },
                    }
                }
            )
        )

        monkeypatch.chdir(tmp_path)
        config = get_fsx_config("us-east-1")

        assert config["enabled"] is True
        assert config["storage_capacity_gib"] == 2400
        assert config["is_region_specific"] is True

    def test_update_fsx_config_region_specific(self, tmp_path, monkeypatch):
        """Test update_fsx_config for region-specific settings."""
        from cli.stacks import update_fsx_config

        cdk_json = tmp_path / "cdk.json"
        cdk_json.write_text(json.dumps({"context": {}}))

        monkeypatch.chdir(tmp_path)
        update_fsx_config({"enabled": True, "storage_capacity_gib": 3600}, "us-west-2")

        with open(cdk_json, encoding="utf-8") as f:
            config = json.load(f)

        assert config["context"]["fsx_lustre_regions"]["us-west-2"]["enabled"] is True
        assert config["context"]["fsx_lustre_regions"]["us-west-2"]["storage_capacity_gib"] == 3600


class TestStackDeploymentOrderExtended:
    """Extended tests for stack deployment ordering."""

    def test_get_stack_deployment_order_mixed(self):
        """Test deployment order with mixed stack types."""
        from cli.stacks import get_stack_deployment_order

        stacks = [
            "gco-us-west-2",
            "gco-monitoring",
            "gco-global",
            "gco-us-east-1",
            "gco-api-gateway",
        ]

        ordered = get_stack_deployment_order(stacks)

        assert ordered[0] == "gco-global"
        assert ordered[1] == "gco-api-gateway"
        assert ordered[2] == "gco-monitoring"
        assert "gco-us-east-1" in ordered
        assert "gco-us-west-2" in ordered


# =============================================================================
# Additional coverage tests for uncovered lines in cli/stacks/
# =============================================================================


class TestStackManagerSyncLambdaSources:
    """Tests for atomic synchronization of canonical shared source copies."""

    def test_sync_lambda_sources_success(self, tmp_path):
        """Shared proxy and TLS files replace each checked-in target."""
        from cli.stacks import StackManager

        lambda_dir = tmp_path / "lambda"
        proxy_source = lambda_dir / "proxy-shared" / "proxy_utils.py"
        tls_source = lambda_dir / "tls-shared" / "backend_tls.py"
        proxy_source.parent.mkdir(parents=True)
        tls_source.parent.mkdir(parents=True)
        proxy_source.write_text("# canonical proxy")
        tls_source.write_text("# canonical tls")
        targets = [
            lambda_dir / "api-gateway-proxy" / "proxy_utils.py",
            lambda_dir / "regional-api-proxy" / "proxy_utils.py",
            lambda_dir / "proxy-shared" / "backend_tls.py",
            lambda_dir / "api-gateway-proxy" / "backend_tls.py",
            lambda_dir / "regional-api-proxy" / "backend_tls.py",
        ]
        for target in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# stale")

        manager = StackManager(MagicMock(), project_root=tmp_path)
        manager._sync_lambda_sources()

        for target in targets[:2]:
            assert target.read_text() == "# canonical proxy"
        for target in targets[2:]:
            assert target.read_text() == "# canonical tls"
        assert not list(lambda_dir.rglob("*.tmp-*"))

    def test_sync_lambda_sources_no_source_dir(self, tmp_path):
        """Missing optional shared sources are a no-op."""
        from cli.stacks import StackManager

        manager = StackManager(MagicMock(), project_root=tmp_path)
        manager._sync_lambda_sources()

    def test_sync_lambda_sources_never_mutates_generated_asset(self, tmp_path):
        """Generated finals are changed only by the locked asset publisher."""
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "kubectl-applier-simple"
        build_dir = tmp_path / "lambda" / "kubectl-applier-simple-build"
        source_dir.mkdir(parents=True)
        build_dir.mkdir(parents=True)
        (source_dir / "handler.py").write_text("# canonical")
        (build_dir / "handler.py").write_text("# existing final")

        manager = StackManager(MagicMock(), project_root=tmp_path)
        manager._sync_lambda_sources()

        assert (build_dir / "handler.py").read_text() == "# existing final"


class TestCheckAndFixStuckStack:
    """Tests for _check_and_fix_stuck_stack auto-recovery."""

    def test_deletes_review_in_progress_stack(self):
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = Path(".")

        mock_cfn = MagicMock()
        stack_id = (
            "arn:aws:cloudformation:us-east-1:123456789012:stack/gco-monitoring/monitoring-id"
        )
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackName": "gco-monitoring",
                    "StackId": stack_id,
                    "StackStatus": "REVIEW_IN_PROGRESS",
                }
            ]
        }
        mock_waiter = MagicMock()
        mock_cfn.get_waiter.return_value = mock_waiter

        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
            patch("boto3.client", return_value=mock_cfn),
        ):
            manager._check_and_fix_stuck_stack("gco-monitoring")

        mock_cfn.delete_stack.assert_called_once_with(StackName=stack_id)
        mock_waiter.wait.assert_called_once_with(
            StackName=stack_id,
            WaiterConfig={"Delay": 10, "MaxAttempts": 60},
        )

    def test_deletes_rollback_complete_stack(self):
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = Path(".")

        mock_cfn = MagicMock()
        stack_id = "arn:aws:cloudformation:us-east-1:123456789012:stack/gco-global/global-id"
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackName": "gco-global",
                    "StackId": stack_id,
                    "StackStatus": "ROLLBACK_COMPLETE",
                }
            ]
        }
        mock_waiter = MagicMock()
        mock_cfn.get_waiter.return_value = mock_waiter

        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
            patch("boto3.client", return_value=mock_cfn),
        ):
            manager._check_and_fix_stuck_stack("gco-global")

        mock_cfn.delete_stack.assert_called_once_with(StackName=stack_id)

    @staticmethod
    def _stuck_stack(events: list[str]):
        """A rolled-back regional stack, its clients, and the order of their calls."""
        from cli.stacks import StackManager

        manager = StackManager.__new__(StackManager)
        manager.config = MagicMock()
        manager.project_root = Path(".")
        stack_id = "arn:aws:cloudformation:us-east-1:123456789012:stack/gco-us-east-1/failed-id"
        cfn = MagicMock()
        cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackName": "gco-us-east-1",
                    "StackId": stack_id,
                    "StackStatus": "ROLLBACK_COMPLETE",
                }
            ]
        }
        resources = [
            ("AWS::Lambda::Function", "gco-us-east-1-HelmInstaller-AAAA", "DELETE_COMPLETE"),
            ("AWS::Lambda::Function", "gco-us-east-1-NeverLogged-BBBB", "DELETE_COMPLETE"),
            ("AWS::Logs::LogGroup", "gco-us-east-1-ProviderLogGroup-CCCC", "DELETE_COMPLETE"),
            ("AWS::Logs::LogGroup", "gco-us-east-1-RetainedLogGroup-DDDD", "DELETE_SKIPPED"),
            ("AWS::S3::Bucket", "gco-us-east-1-bucket", "DELETE_COMPLETE"),
            # A resource the failed create never reached has no physical ID.
            ("AWS::Lambda::Function", "", "DELETE_COMPLETE"),
        ]

        def list_resources(*, StackName: str):
            events.append("list resources")
            assert StackName == stack_id
            return [
                {
                    "StackResourceSummaries": [
                        {
                            "ResourceType": resource_type,
                            "PhysicalResourceId": physical_id,
                            "ResourceStatus": status,
                        }
                        for resource_type, physical_id, status in resources
                    ]
                }
            ]

        cfn.get_paginator.return_value.paginate.side_effect = list_resources
        cfn.delete_stack.side_effect = lambda **_: events.append("delete stack")
        cfn.get_waiter.return_value.wait.side_effect = lambda **_: events.append("stack gone")
        logs = MagicMock()

        def delete_log_group(*, logGroupName: str):
            if "NeverLogged" in logGroupName:
                raise ClientError(
                    {"Error": {"Code": "ResourceNotFoundException", "Message": "no such group"}},
                    "DeleteLogGroup",
                )
            events.append(f"delete {logGroupName}")

        logs.delete_log_group.side_effect = delete_log_group

        def client(service: str, *, region_name: str):
            assert region_name == "us-east-1"
            return {"cloudformation": cfn, "logs": logs}[service]

        return manager, stack_id, cfn, logs, client

    def test_a_rolled_back_stack_takes_its_log_groups_with_it(self, capsys):
        """The names are read before the stack is deleted, and the groups go after it."""
        events: list[str] = []
        manager, _stack_id, cfn, logs, client = self._stuck_stack(events)

        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
            patch("boto3.client", side_effect=client),
        ):
            manager._check_and_fix_stuck_stack("gco-us-east-1")

        assert events == [
            "list resources",
            "delete stack",
            "stack gone",
            # What the function that ran wrote to.
            "delete /aws/lambda/gco-us-east-1-HelmInstaller-AAAA",
            # The explicit group CloudFormation deleted, if Lambda made it again.
            "list resources",
            "delete gco-us-east-1-ProviderLogGroup-CCCC",
        ]
        # A retained group is the operator's to keep, and a bucket has no log group.
        deleted = [call.kwargs["logGroupName"] for call in logs.delete_log_group.call_args_list]
        assert not [name for name in deleted if "Retained" in name or "bucket" in name]
        output = capsys.readouterr().out
        assert "Stack gco-us-east-1 is in ROLLBACK_COMPLETE state, cleaning up..." in output
        assert "Deleted 1 implicit CloudWatch log group(s)" in output
        assert "Deleted 1 CloudWatch log group(s) that Lambda recreated" in output
        assert output.rstrip().endswith("Stack gco-us-east-1 cleaned up, will recreate on deploy")
        cfn.delete_stack.assert_called_once()

    def test_strict_ownership_leaves_the_log_groups_to_its_caller(self):
        """The live validation harness fences and deletes its own log-group generations."""
        events: list[str] = []
        manager, stack_id, cfn, logs, client = self._stuck_stack(events)

        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
            patch("boto3.client", side_effect=client),
        ):
            manager._check_and_fix_stuck_stack(
                "gco-us-east-1", expected_stack_id=stack_id, strict_ownership=True
            )

        assert events == ["delete stack", "stack gone"]
        logs.delete_log_group.assert_not_called()
        cfn.get_paginator.assert_not_called()

    def test_a_stack_that_cannot_be_deleted_keeps_its_log_groups(self):
        """They are the evidence of a failure that is still there."""
        from botocore.exceptions import WaiterError

        events: list[str] = []
        manager, _stack_id, cfn, logs, client = self._stuck_stack(events)
        cfn.get_waiter.return_value.wait.side_effect = WaiterError(
            "stack_delete_complete", "DELETE_FAILED", {}
        )

        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
            patch("boto3.client", side_effect=client),
            pytest.raises(WaiterError),
        ):
            manager._check_and_fix_stuck_stack("gco-us-east-1")

        assert events == ["list resources", "delete stack"]
        logs.delete_log_group.assert_not_called()

    def test_log_groups_that_cannot_be_read_do_not_stop_the_recovery(self, capsys, caplog):
        events: list[str] = []
        manager, _stack_id, cfn, logs, client = self._stuck_stack(events)
        denied = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "ListStackResources"
        )
        cfn.get_paginator.return_value.paginate.side_effect = denied

        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
            patch("boto3.client", side_effect=client),
            caplog.at_level(logging.WARNING),
        ):
            manager._check_and_fix_stuck_stack("gco-us-east-1")

        assert events == ["delete stack", "stack gone"]
        logs.delete_log_group.assert_not_called()
        assert "Could not derive implicit log groups for gco-us-east-1" in caplog.text
        assert "Regenerated log-group cleanup failed for us-east-1:gco-us-east-1" in caplog.text
        assert "cleaned up, will recreate on deploy" in capsys.readouterr().out

    def test_skips_healthy_stack(self):
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = Path(".")

        mock_cfn = MagicMock()
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackName": "gco-us-east-1",
                    "StackId": (
                        "arn:aws:cloudformation:us-east-1:123456789012:"
                        "stack/gco-us-east-1/regional-id"
                    ),
                    "StackStatus": "CREATE_COMPLETE",
                }
            ]
        }

        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
            patch("boto3.client", return_value=mock_cfn),
        ):
            manager._check_and_fix_stuck_stack("gco-us-east-1")

        mock_cfn.delete_stack.assert_not_called()

    def test_handles_nonexistent_stack(self):
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = Path(".")

        mock_cfn = MagicMock()
        mock_cfn.describe_stacks.side_effect = Exception("Stack does not exist")

        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-1"),
            patch("boto3.client", return_value=mock_cfn),
        ):
            # Should not raise
            manager._check_and_fix_stuck_stack("gco-new")

    def test_skips_when_no_region(self):
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = Path(".")

        with patch.object(manager, "_get_deploy_region", return_value=None):
            manager._check_and_fix_stuck_stack("unknown-stack")


class TestDiagnoseDeployFailure:
    """Tests for _diagnose_deploy_failure diagnostics."""

    def test_prints_failed_events(self, capsys):
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = Path(".")

        mock_cfn = MagicMock()
        mock_cfn.describe_stack_events.return_value = {
            "StackEvents": [
                {
                    "LogicalResourceId": "MyResource",
                    "ResourceStatus": "CREATE_FAILED",
                    "ResourceStatusReason": "Resource already exists",
                },
                {
                    "LogicalResourceId": "gco-monitoring",
                    "ResourceStatus": "ROLLBACK_IN_PROGRESS",
                    "ResourceStatusReason": "The following resource(s) failed",
                },
            ]
        }
        mock_cfn.describe_stacks.return_value = {"Stacks": [{"StackStatus": "ROLLBACK_COMPLETE"}]}

        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-2"),
            patch("boto3.client", return_value=mock_cfn),
        ):
            manager._diagnose_deploy_failure("gco-monitoring")

        output = capsys.readouterr().out
        assert "MyResource" in output
        assert "CREATE_FAILED" in output
        assert "Resource already exists" in output
        assert "Suggested fix" in output

    def test_prints_review_in_progress_advice(self, capsys):
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = Path(".")

        mock_cfn = MagicMock()
        mock_cfn.describe_stack_events.return_value = {"StackEvents": []}
        mock_cfn.describe_stacks.return_value = {"Stacks": [{"StackStatus": "REVIEW_IN_PROGRESS"}]}

        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-2"),
            patch("boto3.client", return_value=mock_cfn),
        ):
            manager._diagnose_deploy_failure("gco-monitoring")

        output = capsys.readouterr().out
        assert "delete-stack" in output
        assert "gco-monitoring" in output

    def test_handles_api_error_gracefully(self, capsys):
        """A CloudFormation client failure is swallowed: no exception, no partial diagnostics."""
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = Path(".")
        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-2"),
            patch("boto3.client", side_effect=Exception("API error")) as client,
        ):
            assert manager._diagnose_deploy_failure("gco-monitoring") is None
        # The diagnosis was attempted against the resolved Region and gave up
        # quietly: best-effort diagnostics never add noise to the CDK error.
        client.assert_called_once_with("cloudformation", region_name="us-east-2")
        assert capsys.readouterr().out == ""

    def test_skips_when_no_region(self):
        """Without a resolvable Region there is nothing to query, so no client is built."""
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = Path(".")
        with (
            patch.object(manager, "_get_deploy_region", return_value=None),
            patch("boto3.client") as client,
        ):
            assert manager._diagnose_deploy_failure("unknown-stack") is None
        client.assert_not_called()

    @staticmethod
    def _rolled_back_create_events(stack_name: str) -> list[dict]:
        """Newest-first events of a real rolled-back CREATE.

        Mirrors the shape that hid the S3 ``BucketAlreadyExists`` reason from
        the old first-page-only diagnostics: the terminal ROLLBACK_COMPLETE,
        then a rollback DELETE_COMPLETE row per resource, then the stack-level
        ROLLBACK_IN_PROGRESS verdict, then the cascade-cancelled sibling, and
        only then the resource that actually failed — followed by the create's
        own "User Initiated" start and, older still, a previous operation.
        """
        events: list[dict] = [
            {
                "LogicalResourceId": stack_name,
                "ResourceType": "AWS::CloudFormation::Stack",
                "ResourceStatus": "ROLLBACK_COMPLETE",
            }
        ]
        for index in range(30):
            events.append(
                {
                    "LogicalResourceId": f"Resource{index}",
                    "ResourceType": "AWS::IAM::Role",
                    "ResourceStatus": "DELETE_COMPLETE",
                }
            )
        events.extend(
            [
                {
                    "LogicalResourceId": stack_name,
                    "ResourceType": "AWS::CloudFormation::Stack",
                    "ResourceStatus": "ROLLBACK_IN_PROGRESS",
                    "ResourceStatusReason": (
                        "The following resource(s) failed to create: "
                        "[CostReportBucketEA8CCE7A, AutoDeleteHandler]. "
                        "Rollback requested by user."
                    ),
                },
                {
                    "LogicalResourceId": "AutoDeleteHandler",
                    "ResourceType": "AWS::Lambda::Function",
                    "ResourceStatus": "CREATE_FAILED",
                    "ResourceStatusReason": "Resource creation cancelled",
                },
                {
                    "LogicalResourceId": "CostReportBucketEA8CCE7A",
                    "ResourceType": "AWS::S3::Bucket",
                    "ResourceStatus": "CREATE_FAILED",
                    "ResourceStatusReason": (
                        'Resource handler returned message: "The requested bucket name '
                        'is not available." (HandlerErrorCode: AlreadyExists)'
                    ),
                },
                {
                    "LogicalResourceId": stack_name,
                    "ResourceType": "AWS::CloudFormation::Stack",
                    "ResourceStatus": "CREATE_IN_PROGRESS",
                    "ResourceStatusReason": "User Initiated",
                },
                {
                    "LogicalResourceId": "OlderResource",
                    "ResourceType": "AWS::IAM::Role",
                    "ResourceStatus": "CREATE_FAILED",
                    "ResourceStatusReason": "from a previous operation; must not be shown",
                },
            ]
        )
        return events

    def _manager(self):
        from cli.stacks import StackManager

        manager = StackManager.__new__(StackManager)
        manager.config = MagicMock()
        manager.project_root = Path(".")
        return manager

    def test_surfaces_the_resource_root_cause_behind_rollback_noise(self, capsys):
        manager = self._manager()
        mock_cfn = MagicMock()
        mock_cfn.describe_stack_events.return_value = {
            "StackEvents": self._rolled_back_create_events("gco-monitoring")
        }
        mock_cfn.describe_stacks.return_value = {"Stacks": [{"StackStatus": "ROLLBACK_COMPLETE"}]}
        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-2"),
            patch("boto3.client", return_value=mock_cfn),
        ):
            manager._diagnose_deploy_failure("gco-monitoring")
        output = capsys.readouterr().out
        # The real failure leads, with its resource type and CloudFormation's reason.
        assert "CostReportBucketEA8CCE7A (AWS::S3::Bucket): CREATE_FAILED" in output
        assert "The requested bucket name is not available" in output
        # The stack-level verdict follows (it lists every failed logical id).
        assert "gco-monitoring (AWS::CloudFormation::Stack): ROLLBACK_IN_PROGRESS" in output
        assert output.index("CostReportBucketEA8CCE7A") < output.index("ROLLBACK_IN_PROGRESS")
        # Cascade-cancelled siblings and older operations are noise, not causes.
        diagnosed = [
            line.strip() for line in output.splitlines() if line.startswith("    ") and ":" in line
        ]
        assert not any(line.startswith("AutoDeleteHandler") for line in diagnosed)
        assert "Resource creation cancelled" not in output
        assert "OlderResource" not in output
        assert "previous operation" not in output
        assert "Suggested fix" in output

    def test_walks_event_pages_until_the_operation_start(self, capsys):
        manager = self._manager()
        events = self._rolled_back_create_events("gco-monitoring")
        first_page, second_page = events[:20], events[20:]
        mock_cfn = MagicMock()
        mock_cfn.describe_stack_events.side_effect = [
            {"StackEvents": first_page, "NextToken": "page-2"},
            {"StackEvents": second_page},
        ]
        mock_cfn.describe_stacks.return_value = {"Stacks": [{"StackStatus": "ROLLBACK_COMPLETE"}]}
        with (
            patch.object(manager, "_get_deploy_region", return_value="us-east-2"),
            patch("boto3.client", return_value=mock_cfn),
        ):
            manager._diagnose_deploy_failure("gco-monitoring")
        output = capsys.readouterr().out
        assert "The requested bucket name is not available" in output
        assert mock_cfn.describe_stack_events.call_count == 2
        second_call = mock_cfn.describe_stack_events.call_args_list[1]
        assert second_call.kwargs == {"StackName": "gco-monitoring", "NextToken": "page-2"}

    def test_event_walk_is_bounded_when_no_operation_start_is_found(self):
        from cli.stacks import StackManager

        mock_cfn = MagicMock()
        mock_cfn.describe_stack_events.return_value = {
            "StackEvents": [
                {"LogicalResourceId": "R", "ResourceStatus": "DELETE_COMPLETE"},
            ],
            "NextToken": "again",
        }
        events = StackManager._collect_operation_events(mock_cfn, "gco-monitoring")
        assert len(events) == StackManager._MAX_EVENT_PAGES
        assert mock_cfn.describe_stack_events.call_count == StackManager._MAX_EVENT_PAGES

    def test_update_rollback_start_does_not_end_the_walk(self):
        """An update that rolled back starts at UPDATE_IN_PROGRESS, not at its rollback."""
        from cli.stacks import StackManager

        mock_cfn = MagicMock()
        mock_cfn.describe_stack_events.return_value = {
            "StackEvents": [
                {
                    "LogicalResourceId": "gco-global",
                    "ResourceStatus": "UPDATE_ROLLBACK_IN_PROGRESS",
                    "ResourceStatusReason": "User Initiated",
                },
                {
                    "LogicalResourceId": "Table",
                    "ResourceStatus": "UPDATE_FAILED",
                    "ResourceStatusReason": "Throughput exceeds the current limit",
                },
                {
                    "LogicalResourceId": "gco-global",
                    "ResourceStatus": "UPDATE_IN_PROGRESS",
                    "ResourceStatusReason": "User Initiated",
                },
                {"LogicalResourceId": "Old", "ResourceStatus": "CREATE_FAILED"},
            ]
        }
        events = StackManager._collect_operation_events(mock_cfn, "gco-global")
        assert [event["LogicalResourceId"] for event in events] == [
            "gco-global",
            "Table",
            "gco-global",
        ]
        summary = StackManager._summarize_failure_events(events, "gco-global")
        assert [event["LogicalResourceId"] for event in summary] == ["Table", "gco-global"]
        assert summary[1]["ResourceStatus"] == "UPDATE_ROLLBACK_IN_PROGRESS"

    def test_falls_back_to_raw_failed_events_when_only_cascades_remain(self):
        from cli.stacks import StackManager

        events = [
            {
                "LogicalResourceId": "Handler",
                "ResourceStatus": "CREATE_FAILED",
                "ResourceStatusReason": "Resource creation cancelled",
            },
            {"LogicalResourceId": "Other", "ResourceStatus": "CREATE_COMPLETE"},
        ]
        summary = StackManager._summarize_failure_events(events, "gco-global")
        assert summary == [events[0]]
        assert StackManager._summarize_failure_events([events[1]], "gco-global") == []


class TestSafeRmtree:
    """Tests for _safe_rmtree path validation."""

    def test_refuses_path_without_lambda(self, tmp_path):
        """_safe_rmtree refuses paths that don't contain 'lambda'."""
        from cli.stacks import _safe_rmtree

        bad_dir = tmp_path / "some-dir-build"
        bad_dir.mkdir()
        with pytest.raises(ValueError, match="Refusing to remove"):
            _safe_rmtree(bad_dir)

    def test_refuses_path_not_ending_with_build(self, tmp_path):
        """_safe_rmtree refuses paths that don't end with '-build'."""
        from cli.stacks import _safe_rmtree

        bad_dir = tmp_path / "lambda" / "kubectl-applier-simple"
        bad_dir.mkdir(parents=True)
        with pytest.raises(ValueError, match="Refusing to remove"):
            _safe_rmtree(bad_dir)

    def test_removes_valid_build_dir(self, tmp_path):
        """_safe_rmtree removes a valid Lambda build directory."""
        from cli.stacks import _safe_rmtree

        build_dir = tmp_path / "lambda" / "kubectl-applier-simple-build"
        build_dir.mkdir(parents=True)
        (build_dir / "handler.py").write_text("# test")
        assert build_dir.exists()
        _safe_rmtree(build_dir)
        assert not build_dir.exists()


class TestBuildLambdaPackages:
    """Tests for _build_lambda_packages."""

    def test_builds_package_with_handler_and_manifests(self, tmp_path):
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "kubectl-applier-simple"
        source_dir.mkdir(parents=True)
        (source_dir / "handler.py").write_text("# handler")
        (source_dir / "eks_bearer_token.py").write_text("# token")
        (source_dir / "requirements.txt").write_text("pyyaml\n")
        (tmp_path / "requirements-lock.txt").write_text("pyyaml==6.0.3\n")
        manifests = source_dir / "manifests"
        manifests.mkdir()
        (manifests / "01-test.yaml").write_text("kind: Test")

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = tmp_path

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            manager._build_lambda_packages()

        build_dir = tmp_path / "lambda" / "kubectl-applier-simple-build"
        assert build_dir.exists()
        assert (build_dir / "handler.py").read_text() == "# handler"
        assert (build_dir / "eks_bearer_token.py").read_text() == "# token"
        assert (build_dir / "manifests" / "01-test.yaml").exists()
        mock_run.assert_called_once()

    def test_installs_against_the_lock_and_rebuilds_when_it_changes(self, tmp_path):
        """pip is constrained by the project's lock, which is an input but not shipped."""
        import cli.stacks as stacks_module

        source_dir = tmp_path / "lambda" / "kubectl-applier-simple"
        (source_dir / "manifests").mkdir(parents=True)
        (source_dir / "handler.py").write_text("# handler")
        (source_dir / "eks_bearer_token.py").write_text("# token")
        (source_dir / "requirements.txt").write_text("PyYAML==6.0.3\n")
        lock = tmp_path / "requirements-lock.txt"
        lock.write_text("pyyaml==6.0.3\n")
        manager = stacks_module.StackManager.__new__(stacks_module.StackManager)
        manager.project_root = tmp_path
        build_dir = tmp_path / "lambda" / "kubectl-applier-simple-build"

        with patch("subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
            manager._build_kubectl_lambda()
            assert manager._kubectl_build_is_fresh(source_dir, build_dir)
            manager._build_kubectl_lambda()  # fresh: nothing to install
            assert mock_run.call_count == 1
            lock.write_text("pyyaml==6.0.3\nsix==1.17.0\n")
            assert not manager._kubectl_build_is_fresh(source_dir, build_dir)
            manager._build_kubectl_lambda()

        assert mock_run.call_count == 2
        argv = mock_run.call_args.args[0]
        assert argv[argv.index("-r") + 1] == str(source_dir / "requirements.txt")
        assert argv[argv.index("-c") + 1] == str(lock)
        assert stacks_module._KUBECTL_CDK_ASSET.project_inputs == ("requirements-lock.txt",)
        assert not (build_dir / "requirements-lock.txt").exists()
        assert manager._kubectl_build_is_fresh(source_dir, build_dir)

    def test_a_missing_lock_fails_the_build(self, tmp_path):
        """Without the lock the package cannot be built as locked, so it is not built."""
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "kubectl-applier-simple"
        (source_dir / "manifests").mkdir(parents=True)
        (source_dir / "handler.py").write_text("# handler")
        (source_dir / "requirements.txt").write_text("PyYAML==6.0.3\n")
        manager = StackManager.__new__(StackManager)
        manager.project_root = tmp_path

        with (
            patch("subprocess.run") as mock_run,
            pytest.raises(RuntimeError, match="source inputs are incomplete or unreadable"),
        ):
            manager._build_kubectl_lambda()
        mock_run.assert_not_called()
        assert not (tmp_path / "lambda" / "kubectl-applier-simple-build").exists()

    @staticmethod
    def _kubectl_source(tmp_path, *, token: bool = True):
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "kubectl-applier-simple"
        (source_dir / "manifests").mkdir(parents=True)
        (source_dir / "manifests" / "01-test.yaml").write_text("kind: Test")
        (source_dir / "handler.py").write_text("# handler")
        (source_dir / "requirements.txt").write_text("PyYAML==6.0.3\n")
        if token:
            (source_dir / "eks_bearer_token.py").write_text("# token")
        (tmp_path / "requirements-lock.txt").write_text("pyyaml==6.0.3\n")
        manager = StackManager.__new__(StackManager)
        manager.project_root = tmp_path
        return manager, source_dir, tmp_path / "lambda" / "kubectl-applier-simple-build"

    @staticmethod
    def _v9_4_0_finds_fresh(source_dir, build_dir) -> bool:
        """The kubectl completion check of v9.4.0, which digests only these inputs."""
        import cli.stacks as stacks_module

        manifest = stacks_module._read_build_manifest(build_dir)
        inputs = stacks_module._asset_input_digests(
            source_dir,
            source_inputs=("handler.py", "requirements.txt", "manifests"),
            project_inputs=("requirements-lock.txt",),
        )
        return (
            manifest is not None
            and inputs is not None
            and manifest.get("schema_version") == 1
            and manifest.get("source_digest") == inputs.source
            and manifest.get("project_digest") == inputs.project
            and manifest.get("build_digest") == stacks_module._asset_tree_digest(build_dir)
            and stacks_module._asset_tree_is_world_readable(build_dir)
        )

    def test_the_token_module_is_packaged_and_tracked_apart_from_the_source_digest(self, tmp_path):
        """gco upgrade runs the earlier release's CLI before this release's app.

        Both prepare the package, so each must find the other's build current.
        v9.4.0 digests handler.py, requirements.txt and manifests; the package
        now also carries eks_bearer_token.py, which is compared as a copy
        instead of digested. An edit to it, or a v9.4.0 build without it, is
        stale here, and every build this release publishes is current for
        v9.4.0.
        """
        import cli.stacks as stacks_module

        manager, source_dir, build_dir = self._kubectl_source(tmp_path)
        with patch("subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
            manager._build_kubectl_lambda()
            assert (build_dir / "eks_bearer_token.py").read_text() == "# token"
            assert manager._kubectl_build_is_fresh(source_dir, build_dir)
            assert self._v9_4_0_finds_fresh(source_dir, build_dir)

            (source_dir / "eks_bearer_token.py").write_text("# token, edited")
            assert not manager._kubectl_build_is_fresh(source_dir, build_dir)
            manager._build_kubectl_lambda()
            assert (build_dir / "eks_bearer_token.py").read_text() == "# token, edited"
            assert self._v9_4_0_finds_fresh(source_dir, build_dir)

            # Publish the build again as v9.4.0 does: no copy of the module.
            (build_dir / "eks_bearer_token.py").unlink()
            (build_dir / stacks_module._LAMBDA_BUILD_MANIFEST).unlink()
            inputs = stacks_module._asset_input_digests(
                source_dir,
                source_inputs=stacks_module._KUBECTL_CDK_ASSET.source_inputs,
                project_inputs=stacks_module._KUBECTL_CDK_ASSET.project_inputs,
            )
            assert inputs is not None
            stacks_module._write_build_manifest(build_dir, inputs.source, inputs.project)
            assert self._v9_4_0_finds_fresh(source_dir, build_dir)
            assert not manager._kubectl_build_is_fresh(source_dir, build_dir)
            manager._build_kubectl_lambda()
            manager._build_kubectl_lambda()  # current now: nothing to install

        assert mock_run.call_count == 3
        assert manager._kubectl_build_is_fresh(source_dir, build_dir)
        assert self._v9_4_0_finds_fresh(source_dir, build_dir)

    def test_a_missing_token_module_fails_the_build(self, tmp_path):
        """The handler imports it, so a package without it would fail at its first call."""
        manager, _source_dir, build_dir = self._kubectl_source(tmp_path, token=False)

        with (
            patch("subprocess.run") as mock_run,
            pytest.raises(RuntimeError, match="source inputs are incomplete or unreadable"),
        ):
            manager._build_kubectl_lambda()
        mock_run.assert_not_called()
        assert not build_dir.exists()

    def test_skips_when_source_missing(self, tmp_path):
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = tmp_path

        # Should not raise when source dir doesn't exist
        manager._build_lambda_packages()

    def test_skips_when_requirements_missing(self, tmp_path):
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "kubectl-applier-simple"
        source_dir.mkdir(parents=True)
        (source_dir / "handler.py").write_text("# handler")
        # No requirements.txt

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = tmp_path

        manager._build_lambda_packages()

    def test_cleans_stale_build_dir_before_rebuilding(self, tmp_path):
        """Test that a stale build directory with broken symlinks is cleaned before rebuild."""
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "kubectl-applier-simple"
        source_dir.mkdir(parents=True)
        (source_dir / "handler.py").write_text("# handler")
        (source_dir / "eks_bearer_token.py").write_text("# token")
        (source_dir / "requirements.txt").write_text("pyyaml\n")
        (tmp_path / "requirements-lock.txt").write_text("pyyaml==6.0.3\n")
        manifests = source_dir / "manifests"
        manifests.mkdir()
        (manifests / "01-test.yaml").write_text("kind: Test")

        # Create a stale build dir with a broken symlink (simulates the botocore issue)
        build_dir = tmp_path / "lambda" / "kubectl-applier-simple-build"
        build_dir.mkdir(parents=True)
        stale_dir = build_dir / "botocore" / "data"
        stale_dir.mkdir(parents=True)
        broken_symlink = stale_dir / "dataexchange"
        broken_symlink.symlink_to("/nonexistent/path")
        assert broken_symlink.is_symlink()
        assert not broken_symlink.exists()  # broken symlink

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = tmp_path

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            manager._build_lambda_packages()

        # Stale content should be gone, fresh build in place
        assert build_dir.exists()
        assert (build_dir / "handler.py").read_text() == "# handler"
        assert not (build_dir / "botocore").exists()  # stale dir cleaned


class TestBuildHelmInstallerPackage:
    """Tests for _build_helm_installer_lambda."""

    @pytest.fixture(autouse=True)
    def project_lock(self, tmp_path):
        """The project's requirements-lock.txt, which every helm build copies."""
        lock = tmp_path / "requirements-lock.txt"
        lock.write_text("pyyaml==6.0.3\n")
        return lock

    def test_builds_helm_installer_with_all_files(self, tmp_path):
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "helm-installer"
        source_dir.mkdir(parents=True)
        (source_dir / "handler.py").write_text("# helm handler")
        (source_dir / "charts.yaml").write_text("charts: {}")
        (source_dir / "requirements.txt").write_text("pyyaml\n")
        (source_dir / "Dockerfile").write_text("FROM python:3.14")

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = tmp_path

        manager._build_helm_installer_lambda()

        build_dir = tmp_path / "lambda" / "helm-installer-build"
        assert build_dir.exists()
        assert (build_dir / "handler.py").read_text() == "# helm handler"
        assert (build_dir / "charts.yaml").read_text() == "charts: {}"
        assert (build_dir / "requirements.txt").read_text() == "pyyaml\n"
        assert (build_dir / "Dockerfile").read_text() == "FROM python:3.14"
        assert (build_dir / "requirements-lock.txt").read_text() == "pyyaml==6.0.3\n"

    def test_a_lock_change_rebuilds_the_context_with_the_new_lock(self, tmp_path, project_lock):
        """The lock is an input of the Docker context, not only a copied file."""
        import cli.stacks as stacks_module

        source_dir = tmp_path / "lambda" / "helm-installer"
        source_dir.mkdir(parents=True)
        (source_dir / "Dockerfile").write_text("FROM python:3.14")
        manager = stacks_module.StackManager.__new__(stacks_module.StackManager)
        manager.project_root = tmp_path
        build_dir = tmp_path / "lambda" / "helm-installer-build"

        manager._build_helm_installer_lambda()
        assert manager._helm_build_is_fresh(source_dir, build_dir)
        project_lock.write_text("pyyaml==6.0.3\nsix==1.17.0\n")
        assert not manager._helm_build_is_fresh(source_dir, build_dir)
        manager._build_helm_installer_lambda()

        assert (build_dir / "requirements-lock.txt").read_text() == "pyyaml==6.0.3\nsix==1.17.0\n"
        assert manager._helm_build_is_fresh(source_dir, build_dir)
        assert stacks_module._HELM_CDK_ASSET.project_inputs == HELM_PROJECT_INPUTS

    def test_a_missing_lock_fails_the_build(self, tmp_path, project_lock):
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "helm-installer"
        source_dir.mkdir(parents=True)
        (source_dir / "Dockerfile").write_text("FROM python:3.14")
        project_lock.unlink()
        manager = StackManager.__new__(StackManager)
        manager.project_root = tmp_path

        with pytest.raises(RuntimeError, match="source inputs are incomplete or unreadable"):
            manager._build_helm_installer_lambda()
        assert not (tmp_path / "lambda" / "helm-installer-build").exists()

    def test_skips_when_source_missing(self, tmp_path):
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = tmp_path

        # Should not raise when source dir doesn't exist
        manager._build_helm_installer_lambda()

        build_dir = tmp_path / "lambda" / "helm-installer-build"
        assert not build_dir.exists()

    def test_cleans_stale_build_dir_before_rebuilding(self, tmp_path):
        """Test that a stale build directory is cleaned before rebuild."""
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "helm-installer"
        source_dir.mkdir(parents=True)
        (source_dir / "handler.py").write_text("# new handler")
        (source_dir / "charts.yaml").write_text("charts: {keda: {}}")
        (source_dir / "Dockerfile").write_text("FROM python:3.14")

        # Create a stale build dir with old content
        build_dir = tmp_path / "lambda" / "helm-installer-build"
        build_dir.mkdir(parents=True)
        (build_dir / "handler.py").write_text("# old handler")
        (build_dir / "charts.yaml").write_text("charts: {}")
        (build_dir / "stale_file.txt").write_text("should be removed")

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = tmp_path

        manager._build_helm_installer_lambda()

        # Stale content should be gone, fresh build in place
        assert build_dir.exists()
        assert (build_dir / "handler.py").read_text() == "# new handler"
        assert (build_dir / "charts.yaml").read_text() == "charts: {keda: {}}"
        assert not (build_dir / "stale_file.txt").exists()

    def test_skips_pycache_directory(self, tmp_path):
        """Test that __pycache__ is not copied to the build directory."""
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "helm-installer"
        source_dir.mkdir(parents=True)
        (source_dir / "handler.py").write_text("# handler")
        (source_dir / "charts.yaml").write_text("charts: {}")
        (source_dir / "Dockerfile").write_text("FROM python:3.14")
        pycache = source_dir / "__pycache__"
        pycache.mkdir()
        (pycache / "handler.cpython-314.pyc").write_bytes(b"\x00")

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = tmp_path

        manager._build_helm_installer_lambda()

        build_dir = tmp_path / "lambda" / "helm-installer-build"
        assert build_dir.exists()
        assert not (build_dir / "__pycache__").exists()

    def test_charts_yaml_changes_reflected_in_build(self, tmp_path):
        """Test that updating charts.yaml and rebuilding produces fresh content."""
        from cli.stacks import StackManager

        source_dir = tmp_path / "lambda" / "helm-installer"
        source_dir.mkdir(parents=True)
        (source_dir / "handler.py").write_text("# handler")
        (source_dir / "Dockerfile").write_text("FROM python:3.14")

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = tmp_path

        # First build with original charts
        (source_dir / "charts.yaml").write_text("charts: {keda: {enabled: true}}")
        manager._build_helm_installer_lambda()
        build_dir = tmp_path / "lambda" / "helm-installer-build"
        assert "keda" in (build_dir / "charts.yaml").read_text()

        # Update charts.yaml and rebuild
        (source_dir / "charts.yaml").write_text(
            "charts: {keda: {enabled: true}, yunikorn: {enabled: true}}"
        )
        manager._build_helm_installer_lambda()
        assert "yunikorn" in (build_dir / "charts.yaml").read_text()

    def test_build_lambda_packages_calls_both_builders(self, tmp_path):
        """Test that _build_lambda_packages calls both kubectl and helm builders."""
        from cli.stacks import StackManager

        config = MagicMock()
        manager = StackManager.__new__(StackManager)
        manager.config = config
        manager.project_root = tmp_path

        with (
            patch.object(manager, "_build_kubectl_lambda") as mock_kubectl,
            patch.object(manager, "_build_helm_installer_lambda") as mock_helm,
        ):
            manager._build_lambda_packages()
            mock_kubectl.assert_called_once()
            mock_helm.assert_called_once()


class TestStackManagerDeployWithOptions:
    """Tests for deploy method with various options."""

    @pytest.fixture(autouse=True)
    def isolate_named_deploy_boundaries(self):
        """Stub AWS-facing preflight boundaries outside these argv tests."""
        from cli.stacks import StackManager

        with (
            patch.object(StackManager, "_get_deploy_region", return_value="us-east-1"),
            patch.object(StackManager, "ensure_bootstrapped", return_value=True),
            patch.object(StackManager, "_check_and_fix_stuck_stack"),
            patch.object(StackManager, "_mirror_images_if_enabled"),
            patch.object(StackManager, "_get_stack_status", return_value=None),
            patch.object(StackManager, "_diagnose_deploy_failure"),
        ):
            yield

    def test_deploy_with_all_options(self):
        """Test deploy with all options specified."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_sync_lambda_sources"),
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.deploy(
                stack_name="test-stack",
                require_approval=False,
                outputs_file="outputs.json",
                parameters={"Param1": "Value1"},
                tags={"Env": "test"},
                progress="bar",
                output_dir="/tmp/cdk-out",  # nosec B108  # test fixture using temp directory
            )

            assert result is True
            # Verify command includes all options
            call_args = mock_run.call_args[0][0]
            assert "--outputs-file" in call_args
            assert "--parameters" in call_args
            assert "--tags" in call_args
            assert "--output" in call_args

    def test_deploy_all_stacks(self):
        """Test deploy with all_stacks=True."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_sync_lambda_sources"),
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.deploy(all_stacks=True, require_approval=False)

            assert result is True
            call_args = mock_run.call_args[0][0]
            assert "--all" in call_args


class TestStackManagerDestroyWithOptions:
    """Tests for destroy method with various options."""

    def test_destroy_with_output_dir(self):
        """Test destroy with custom output directory."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.destroy(
                stack_name="test-stack",
                force=True,
                output_dir="/tmp/cdk-out",  # nosec B108  # test fixture using temp directory
            )

            assert result is True
            call_args = mock_run.call_args[0][0]
            assert "--output" in call_args

    def test_destroy_all_stacks(self):
        """Test destroy with all_stacks=True."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.destroy(all_stacks=True, force=True)

            assert result is True
            call_args = mock_run.call_args[0][0]
            assert "--all" in call_args


class TestStackManagerDestroyAnalyticsFallback:
    """Tests for the analytics destroy fallback when the toggle is disabled."""

    def test_destroy_enables_toggle_when_stack_exists(self):
        """When analytics toggle is off but stack exists, destroy enables it first."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        config.api_gateway_region = "us-east-2"

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(
                StackManager, "_stack_exists_in_cloudformation", return_value=True
            ) as mock_exists,
            patch.object(
                StackManager, "_ensure_analytics_enabled_for_destroy", return_value=True
            ) as mock_enable,
            patch.object(StackManager, "_restore_analytics_disabled") as mock_restore,
            # Patch the dependency-removal helper so we only exercise
            # the toggle / CDK / fallback logic here.
            patch.object(
                StackManager, "_remove_api_gateway_analytics_dependency", return_value=True
            ),
        ):
            # CDK destroy succeeds (because we enabled the toggle)
            mock_run.return_value = MagicMock(returncode=0)
            # After CDK destroy, stack no longer exists
            mock_exists.side_effect = [True, False]

            manager = StackManager(config)
            result = manager.destroy(stack_name="gco-analytics", force=True)

            assert result is True
            mock_enable.assert_called_once()
            mock_restore.assert_called_once()

    def test_destroy_falls_back_to_cloudformation_when_cdk_doesnt_delete(self):
        """If CDK destroy succeeds but stack still exists, use CloudFormation."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_stack_exists_in_cloudformation") as mock_exists,
            patch.object(StackManager, "_ensure_analytics_enabled_for_destroy", return_value=True),
            patch.object(StackManager, "_restore_analytics_disabled"),
            patch.object(
                StackManager, "_cloudformation_delete_stack", return_value=True
            ) as mock_cfn_delete,
            patch.object(
                StackManager, "_remove_api_gateway_analytics_dependency", return_value=True
            ),
        ):
            mock_run.return_value = MagicMock(returncode=0)
            # Stack still exists after CDK destroy
            mock_exists.return_value = True

            manager = StackManager(config)
            result = manager.destroy(stack_name="gco-analytics", force=True)

            assert result is True
            mock_cfn_delete.assert_called_once_with("gco-analytics")

    def test_destroy_skips_toggle_for_non_analytics_stacks(self):
        """Non-analytics stacks don't trigger the toggle logic."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "_ensure_analytics_enabled_for_destroy") as mock_enable,
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.destroy(stack_name="gco-us-east-1", force=True)

            assert result is True
            mock_enable.assert_not_called()


class TestStackManagerDestroyExclusively:
    """Tests for --exclusively flag and API gateway dependency removal."""

    def test_destroy_passes_exclusively_flag(self):
        """Destroy of a specific stack passes --exclusively to CDK."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(
                StackManager, "_remove_api_gateway_analytics_dependency", return_value=True
            ),
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.destroy(stack_name="gco-analytics", force=True)

            assert result is True
            call_args = mock_run.call_args[0][0]
            assert "--exclusively" in call_args
            assert "gco-analytics" in call_args

    def test_destroy_all_does_not_pass_exclusively(self):
        """Destroy --all does not pass --exclusively."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch.object(StackManager, "_run_cdk") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.destroy(all_stacks=True, force=True)

            assert result is True
            call_args = mock_run.call_args[0][0]
            assert "--exclusively" not in call_args
            assert "--all" in call_args

    def test_destroy_analytics_calls_remove_api_gateway_dependency(self):
        """Destroying analytics stack removes API gateway dependency first."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        config.api_gateway_region = "us-east-2"

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(
                StackManager, "_remove_api_gateway_analytics_dependency", return_value=True
            ) as mock_remove,
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            manager.destroy(stack_name="gco-analytics", force=True)

            mock_remove.assert_called_once()

    def test_destroy_non_analytics_skips_api_gateway_dependency(self):
        """Non-analytics stacks don't trigger API gateway dependency removal."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(
                StackManager, "_remove_api_gateway_analytics_dependency", return_value=True
            ) as mock_remove,
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            manager.destroy(stack_name="gco-us-east-1", force=True)

            mock_remove.assert_not_called()

    def test_destroy_analytics_aborts_when_api_gateway_still_imports(self):
        """If the api-gateway still imports analytics exports after the
        redeploy attempt, the destroy must abort instead of cascading
        into a guaranteed-fail CloudFormation delete."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        config.api_gateway_region = "us-east-2"

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(
                StackManager, "_remove_api_gateway_analytics_dependency", return_value=False
            ) as mock_remove,
        ):
            manager = StackManager(config)
            result = manager.destroy(stack_name="gco-analytics", force=True)

            # Short-circuits before invoking cdk destroy.
            assert result is False
            mock_remove.assert_called_once()
            mock_run.assert_not_called()


class TestRemoveApiGatewayAnalyticsDependency:
    """Tests for the redeploy/skip logic in _remove_api_gateway_analytics_dependency."""

    def test_skips_redeploy_when_api_gateway_does_not_exist(self):
        """If gco-api-gateway isn't in CloudFormation, no consumer can
        exist, so the expensive redeploy is skipped and the destroy is
        marked safe."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"

        with (
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "deploy") as mock_deploy,
        ):
            manager = StackManager(config)
            result = manager._remove_api_gateway_analytics_dependency()

            assert result is True
            mock_deploy.assert_not_called()

    def test_skips_redeploy_when_no_analytics_imports(self):
        """If gco-api-gateway exists but doesn't import from gco-analytics
        (e.g. analytics was never fully wired up), skip the redeploy."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"

        with (
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=True),
            patch.object(StackManager, "_api_gateway_imports_from_analytics", return_value=False),
            patch.object(StackManager, "deploy") as mock_deploy,
        ):
            manager = StackManager(config)
            result = manager._remove_api_gateway_analytics_dependency()

            assert result is True
            mock_deploy.assert_not_called()

    def test_redeploy_failure_is_fatal_when_imports_remain(self):
        """If the redeploy fails and api-gateway still imports analytics
        exports, the destroy must be blocked."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"

        # The second call (post-redeploy recheck) also reports imports.
        with (
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=True),
            patch.object(StackManager, "_api_gateway_imports_from_analytics", return_value=True),
            patch.object(StackManager, "deploy", return_value=False),
            patch("cli.stacks.destroy.get_analytics_config", return_value={"enabled": True}),
            patch("cli.stacks.destroy.update_analytics_config"),
        ):
            manager = StackManager(config)
            result = manager._remove_api_gateway_analytics_dependency()

            assert result is False

    def test_redeploy_failure_is_tolerated_when_consumer_vanished(self):
        """If the redeploy failed because api-gateway was auto-deleted
        by the ROLLBACK_COMPLETE cleanup, the post-redeploy recheck
        finds no imports and the destroy is allowed to proceed."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"

        import_results = iter([True, False])

        with (
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=True),
            patch.object(
                StackManager,
                "_api_gateway_imports_from_analytics",
                side_effect=lambda: next(import_results),
            ),
            patch.object(StackManager, "deploy", return_value=False),
            patch("cli.stacks.destroy.get_analytics_config", return_value={"enabled": True}),
            patch("cli.stacks.destroy.update_analytics_config"),
        ):
            manager = StackManager(config)
            result = manager._remove_api_gateway_analytics_dependency()

            assert result is True


class TestApiGatewayImportsFromAnalytics:
    """Tests for the CloudFormation-based export/import detection helper."""

    def test_returns_false_when_no_analytics_exports(self):
        """If no exports are owned by gco-analytics, no imports can exist."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        config.api_gateway_region = "us-east-2"

        mock_cfn = MagicMock()
        mock_paginator = MagicMock()
        mock_paginator.paginate.return_value = [
            {
                "Exports": [
                    {
                        "Name": "other-export",
                        "ExportingStackId": (
                            "arn:aws:cloudformation:us-east-2:111:stack/gco-global/abc"
                        ),
                    }
                ]
            }
        ]
        mock_cfn.get_paginator.return_value = mock_paginator

        with patch("boto3.client", return_value=mock_cfn):
            manager = StackManager(config)
            assert manager._api_gateway_imports_from_analytics() is False

    def test_returns_true_when_api_gateway_is_importer(self):
        """If gco-api-gateway appears in the Imports list for any
        gco-analytics export, return True."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        config.api_gateway_region = "us-east-2"

        mock_cfn = MagicMock()
        export_paginator = MagicMock()
        export_paginator.paginate.return_value = [
            {
                "Exports": [
                    {
                        "Name": "gco-analytics:CognitoPoolArn",
                        "ExportingStackId": (
                            "arn:aws:cloudformation:us-east-2:111:stack/gco-analytics/abc"
                        ),
                    }
                ]
            }
        ]
        import_paginator = MagicMock()
        import_paginator.paginate.return_value = [{"Imports": ["gco-api-gateway"]}]

        def get_paginator(op_name):
            return export_paginator if op_name == "list_exports" else import_paginator

        mock_cfn.get_paginator.side_effect = get_paginator

        with patch("boto3.client", return_value=mock_cfn):
            manager = StackManager(config)
            assert manager._api_gateway_imports_from_analytics() is True

    def test_returns_false_when_no_importers(self):
        """Export exists but has no consumers yet."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        config.api_gateway_region = "us-east-2"

        mock_cfn = MagicMock()
        export_paginator = MagicMock()
        export_paginator.paginate.return_value = [
            {
                "Exports": [
                    {
                        "Name": "gco-analytics:CognitoPoolArn",
                        "ExportingStackId": (
                            "arn:aws:cloudformation:us-east-2:111:stack/gco-analytics/abc"
                        ),
                    }
                ]
            }
        ]
        import_paginator = MagicMock()
        import_paginator.paginate.return_value = [{"Imports": []}]

        def get_paginator(op_name):
            return export_paginator if op_name == "list_exports" else import_paginator

        mock_cfn.get_paginator.side_effect = get_paginator

        with patch("boto3.client", return_value=mock_cfn):
            manager = StackManager(config)
            assert manager._api_gateway_imports_from_analytics() is False


class TestStackManagerDeployAnalyticsAutoApiGateway:
    """Tests for auto-deploying API gateway after analytics deploy."""

    def test_deploy_analytics_triggers_api_gateway_deploy(self):
        """After deploying gco-analytics, gco-api-gateway is auto-deployed."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        config.api_gateway_region = "us-east-2"

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "_get_deploy_region", return_value="us-east-2"),
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_check_and_fix_stuck_stack"),
            patch.object(StackManager, "ensure_bootstrapped", return_value=True),
            patch.object(StackManager, "_mirror_images_if_enabled"),
            patch.object(StackManager, "_get_stack_status", return_value="CREATE_COMPLETE"),
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            manager._lambda_packages_rebuilt = True
            manager._lambda_sources_synced = True
            result = manager.deploy(stack_name="gco-analytics", require_approval=False)

            assert result is True
            # Should be called twice: once for analytics, once for api-gateway.
            assert mock_run.call_count == 2
            second_call_args = mock_run.call_args_list[1][0][0]
            assert "gco-api-gateway" in second_call_args

    def test_deploy_non_analytics_does_not_trigger_api_gateway(self):
        """Deploying a non-analytics stack does not auto-deploy API gateway."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "_get_deploy_region", return_value="us-east-1"),
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_check_and_fix_stuck_stack"),
            patch.object(StackManager, "ensure_bootstrapped", return_value=True),
            patch.object(StackManager, "_mirror_images_if_enabled"),
            patch.object(StackManager, "_get_stack_status", return_value="CREATE_COMPLETE"),
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            manager._lambda_packages_rebuilt = True
            manager._lambda_sources_synced = True
            result = manager.deploy(stack_name="gco-us-east-1", require_approval=False)

            assert result is True
            # Only called once (no follow-up API gateway deploy).
            assert mock_run.call_count == 1


class TestStackManagerOrchestratedParallel:
    """Tests for orchestrated deploy/destroy with parallel execution."""

    def test_deploy_orchestrated_parallel(self):
        """Test orchestrated deployment with parallel regional stacks."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-us-east-1",
                "gco-us-west-2",
                "gco-monitoring",
            ]
            mock_deploy.return_value = True

            manager = StackManager(config)
            success, successful, failed = manager.deploy_orchestrated(
                require_approval=False,
                parallel=True,
                max_workers=2,
            )

            assert success is True
            assert len(successful) == 4
            assert len(failed) == 0

    def test_destroy_orchestrated_parallel(self):
        """Test orchestrated destruction with parallel regional stacks."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "destroy") as mock_destroy,
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-us-east-1",
                "gco-us-west-2",
                "gco-monitoring",
            ]
            mock_destroy.return_value = True

            manager = StackManager(config)
            success, successful, failed = manager.destroy_orchestrated(
                force=True,
                parallel=True,
                max_workers=2,
            )

            assert success is True
            assert len(successful) == 4
            assert len(failed) == 0

    def test_deploy_orchestrated_parallel_with_failure(self):
        """Test orchestrated deployment with parallel failure."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "deploy") as mock_deploy,
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-us-east-1",
                "gco-us-west-2",
            ]

            # Use a function to return results based on stack name, not call order
            # This handles the non-deterministic order of parallel execution
            def deploy_side_effect(stack_name, **kwargs):
                return stack_name != "gco-us-west-2"

            mock_deploy.side_effect = deploy_side_effect

            manager = StackManager(config)
            success, _successful, failed = manager.deploy_orchestrated(
                require_approval=False,
                parallel=True,
            )

            assert success is False
            assert "gco-us-west-2" in failed


class TestStackManagerGetStackStatus:
    """Tests for get_stack_status method."""

    def test_get_stack_status_success(self):
        """Test successful stack status retrieval."""
        from datetime import UTC, datetime

        from cli.stacks import StackManager

        config = MagicMock()

        with patch("boto3.client") as mock_boto:
            mock_cf = MagicMock()
            mock_boto.return_value = mock_cf
            mock_cf.describe_stacks.return_value = {
                "Stacks": [
                    {
                        "StackName": "test-stack",
                        "StackStatus": "CREATE_COMPLETE",
                        "CreationTime": datetime(2024, 1, 1, tzinfo=UTC),
                        "LastUpdatedTime": datetime(2024, 1, 2, tzinfo=UTC),
                        "Outputs": [{"OutputKey": "Key1", "OutputValue": "Value1"}],
                        "Tags": [{"Key": "Env", "Value": "test"}],
                    }
                ]
            }

            manager = StackManager(config)
            status = manager.get_stack_status("test-stack", "us-east-1")

            assert status is not None
            assert status.name == "test-stack"
            assert status.status == "CREATE_COMPLETE"
            assert status.outputs == {"Key1": "Value1"}
            assert status.tags == {"Env": "test"}

    def test_get_stack_status_not_found(self):
        """Test stack status when stack not found."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch("boto3.client") as mock_boto:
            mock_cf = MagicMock()
            mock_boto.return_value = mock_cf
            mock_cf.describe_stacks.return_value = {"Stacks": []}

            manager = StackManager(config)
            status = manager.get_stack_status("nonexistent", "us-east-1")

            assert status is None

    def test_get_stack_status_error(self):
        """A failure that is not "does not exist" reaches the caller."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch("boto3.client") as mock_boto:
            mock_cf = MagicMock()
            mock_boto.return_value = mock_cf
            mock_cf.describe_stacks.side_effect = Exception("API error")

            manager = StackManager(config)
            with pytest.raises(Exception, match="API error"):
                manager.get_stack_status("test-stack", "us-east-1")

    def test_get_stack_status_reports_a_missing_stack_as_none(self):
        """CloudFormation's "does not exist" answer is the only None."""
        from cli.stacks import StackManager

        missing = ClientError(
            {
                "Error": {
                    "Code": "ValidationError",
                    "Message": "Stack with id test-stack does not exist",
                }
            },
            "DescribeStacks",
        )
        with patch("boto3.client") as mock_boto:
            mock_boto.return_value.describe_stacks.side_effect = missing

            assert StackManager(MagicMock()).get_stack_status("test-stack", "us-east-1") is None

    @pytest.mark.parametrize(
        ("code", "message"),
        [
            ("AccessDenied", "User is not authorized to perform cloudformation:DescribeStacks"),
            ("Throttling", "Rate exceeded"),
            ("ValidationError", "1 validation error detected: StackName failed to satisfy"),
        ],
    )
    def test_get_stack_status_raises_every_other_client_error(self, code, message):
        """Denied, throttled or malformed reads are never mistaken for an absent stack."""
        from cli.stacks import StackManager

        failure = ClientError({"Error": {"Code": code, "Message": message}}, "DescribeStacks")
        with patch("boto3.client") as mock_boto:
            mock_boto.return_value.describe_stacks.side_effect = failure

            with pytest.raises(ClientError) as excinfo:
                StackManager(MagicMock()).get_stack_status("test-stack", "us-east-1")

        assert excinfo.value is failure


class TestStackManagerGetOutputs:
    """Tests for get_outputs method."""

    def test_get_outputs_success(self):
        """Test successful outputs retrieval."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch("boto3.client") as mock_boto:
            mock_cf = MagicMock()
            mock_boto.return_value = mock_cf
            mock_cf.describe_stacks.return_value = {
                "Stacks": [
                    {
                        "Outputs": [
                            {"OutputKey": "Key1", "OutputValue": "Value1"},
                            {"OutputKey": "Key2", "OutputValue": "Value2"},
                        ]
                    }
                ]
            }

            manager = StackManager(config)
            outputs = manager.get_outputs("test-stack", "us-east-1")

            assert outputs == {"Key1": "Value1", "Key2": "Value2"}

    def test_get_outputs_empty(self):
        """Test outputs when stack has no outputs."""
        from cli.stacks import StackManager

        config = MagicMock()

        with patch("boto3.client") as mock_boto:
            mock_cf = MagicMock()
            mock_boto.return_value = mock_cf
            mock_cf.describe_stacks.return_value = {"Stacks": [{}]}

            manager = StackManager(config)
            outputs = manager.get_outputs("test-stack", "us-east-1")

            assert outputs == {}


class TestContainerRuntimeDetectionExtended:
    """Extended tests for container runtime detection."""

    @pytest.fixture(autouse=True)
    def reset_runtime_cache(self):
        """Reset the container runtime cache before each test."""
        import cli.stacks as stacks_module

        stacks_module.deploy._container_runtime_probe = None
        yield
        stacks_module.deploy._container_runtime_probe = None

    def test_detect_finch_when_docker_fails(self):
        """Test finch detection when docker command fails."""
        from cli.stacks import _detect_container_runtime

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("CDK_DOCKER", None)

            with patch("shutil.which") as mock_which:

                def which_side_effect(cmd):
                    if cmd == "docker":
                        return "/usr/bin/docker"
                    if cmd == "finch":
                        return "/usr/local/bin/finch"
                    return None

                mock_which.side_effect = which_side_effect

                with patch("subprocess.run") as mock_run:

                    def run_side_effect(cmd, **kwargs):
                        if cmd[0] == "docker":
                            raise Exception("Docker not running")
                        if cmd[0] == "finch":
                            return MagicMock(returncode=0)
                        return MagicMock(returncode=1)

                    mock_run.side_effect = run_side_effect
                    result = _detect_container_runtime()
                    assert result == "finch"

    def test_detect_finch_timeout(self):
        """Test handling of finch info timeout."""
        from cli.stacks import _detect_container_runtime

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("CDK_DOCKER", None)

            with patch("shutil.which") as mock_which:

                def which_side_effect(cmd):
                    if cmd == "docker":
                        return None
                    if cmd == "finch":
                        return "/usr/local/bin/finch"
                    return None

                mock_which.side_effect = which_side_effect

                with patch("subprocess.run") as mock_run:
                    mock_run.side_effect = subprocess.TimeoutExpired("finch", 5)
                    result = _detect_container_runtime()
                    assert result is None

    def test_detect_podman_when_docker_and_finch_unavailable(self):
        """Test podman detection when docker and finch are not available."""
        from cli.stacks import _detect_container_runtime

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("CDK_DOCKER", None)

            with patch("shutil.which") as mock_which:

                def which_side_effect(cmd):
                    if cmd == "docker":
                        return None
                    if cmd == "finch":
                        return None
                    if cmd == "podman":
                        return "/usr/local/bin/podman"
                    return None

                mock_which.side_effect = which_side_effect

                with patch("subprocess.run") as mock_run:
                    mock_run.return_value = MagicMock(returncode=0)
                    result = _detect_container_runtime()
                    assert result == "podman"

    def test_detect_podman_timeout(self):
        """Test handling of podman info timeout."""
        from cli.stacks import _detect_container_runtime

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop("CDK_DOCKER", None)

            with patch("shutil.which") as mock_which:

                def which_side_effect(cmd):
                    if cmd == "docker":
                        return None
                    if cmd == "finch":
                        return None
                    if cmd == "podman":
                        return "/usr/local/bin/podman"
                    return None

                mock_which.side_effect = which_side_effect

                with patch("subprocess.run") as mock_run:
                    mock_run.side_effect = subprocess.TimeoutExpired("podman", 5)
                    result = _detect_container_runtime()
                    assert result is None


class TestStackManagerBootstrapOptions:
    """Tests for bootstrap method with various options."""

    def test_bootstrap_with_region_only(self):
        """Test bootstrap with region only."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_ensure_lambda_build"),
        ):
            mock_run.return_value = MagicMock(returncode=0)

            manager = StackManager(config)
            result = manager.bootstrap(region="us-east-1")

            assert result is True
            call_args = mock_run.call_args[0][0]
            assert "aws://unknown-account/us-east-1" in call_args

    def test_bootstrap_failure(self):
        """Test bootstrap failure."""
        from cli.stacks import StackManager

        config = MagicMock()

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_ensure_lambda_build"),
        ):
            mock_run.return_value = MagicMock(returncode=1)

            manager = StackManager(config)
            result = manager.bootstrap(region="us-east-1")

            assert result is False


class TestCleanupEksSecurityGroups:
    """Tests for EKS security group cleanup during destroy."""

    def test_cleanup_finds_and_deletes_orphaned_sg(self):
        """Test that cleanup finds and deletes an orphaned EKS security group."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"

        mock_ec2 = MagicMock()
        mock_ec2.describe_security_groups.return_value = {
            "SecurityGroups": [
                {
                    "GroupId": "sg-12345",
                    "GroupName": "eks-cluster-sg-gco-us-east-1-123456",
                    "Tags": [{"Key": "aws:eks:cluster-name", "Value": "gco-us-east-1"}],
                }
            ]
        }
        mock_ec2.describe_network_interfaces.return_value = {"NetworkInterfaces": []}

        with (
            patch("boto3.client", return_value=mock_ec2),
            patch.object(StackManager, "_find_project_root", return_value=Path(".")),
        ):
            manager = StackManager(config)
            manager._cleanup_eks_security_groups("gco-us-east-1")

            mock_ec2.describe_security_groups.assert_called_once_with(
                Filters=[
                    {"Name": "group-name", "Values": ["eks-cluster-sg-gco-us-east-1-*"]},
                    {"Name": "tag:aws:eks:cluster-name", "Values": ["gco-us-east-1"]},
                ]
            )
            mock_ec2.delete_security_group.assert_called_once_with(GroupId="sg-12345")

    def test_cleanup_leaves_other_clusters_security_groups_alone(self):
        """gco-us-east-1's name prefix also matches the group of gco-us-east-1-dev."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        mock_ec2 = MagicMock()
        mock_ec2.describe_security_groups.return_value = {
            "SecurityGroups": [
                {
                    "GroupId": "sg-dev",
                    "GroupName": "eks-cluster-sg-gco-us-east-1-dev-987654",
                    "Tags": [{"Key": "aws:eks:cluster-name", "Value": "gco-us-east-1-dev"}],
                },
                {"GroupId": "sg-untagged", "GroupName": "eks-cluster-sg-gco-us-east-1-555"},
                {
                    "GroupId": "sg-own",
                    "GroupName": "eks-cluster-sg-gco-us-east-1-123456",
                    "Tags": [{"Key": "aws:eks:cluster-name", "Value": "gco-us-east-1"}],
                },
            ]
        }
        mock_ec2.describe_network_interfaces.return_value = {"NetworkInterfaces": []}
        with (
            patch("boto3.client", return_value=mock_ec2),
            patch.object(StackManager, "_find_project_root", return_value=Path(".")),
        ):
            outcome = StackManager(config)._cleanup_eks_security_groups("gco-us-east-1")

        mock_ec2.delete_security_group.assert_called_once_with(GroupId="sg-own")
        mock_ec2.describe_network_interfaces.assert_called_once_with(
            Filters=[{"Name": "group-id", "Values": ["sg-own"]}]
        )
        assert outcome["inspected"] == 1
        assert {"Name": "tag:aws:eks:cluster-name", "Values": ["gco-us-east-1"]} in (
            mock_ec2.describe_security_groups.call_args.kwargs["Filters"]
        )

    def test_cleanup_waits_for_enis_before_deleting_sg(self):
        """Service-managed ENIs block cleanup without being detached or deleted."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"

        mock_ec2 = MagicMock()
        mock_ec2.describe_security_groups.return_value = {
            "SecurityGroups": [
                {
                    "GroupId": "sg-12345",
                    "GroupName": "eks-cluster-sg-gco-us-east-1-123456",
                    "Tags": [{"Key": "aws:eks:cluster-name", "Value": "gco-us-east-1"}],
                }
            ]
        }
        mock_ec2.describe_network_interfaces.return_value = {
            "NetworkInterfaces": [
                {
                    "NetworkInterfaceId": "eni-abc123",
                    "Attachment": {"AttachmentId": "attach-xyz"},
                }
            ]
        }

        with (
            patch("boto3.client", return_value=mock_ec2),
            patch("time.sleep"),
            patch.object(StackManager, "_find_project_root", return_value=Path(".")),
        ):
            manager = StackManager(config)
            outcome = manager._cleanup_eks_security_groups("gco-us-east-1")

            mock_ec2.detach_network_interface.assert_not_called()
            mock_ec2.delete_network_interface.assert_not_called()
            mock_ec2.delete_security_group.assert_not_called()
            assert outcome["blocked_by_enis"] == [
                {
                    "group_id": "sg-12345",
                    "group_name": "eks-cluster-sg-gco-us-east-1-123456",
                    "network_interface_ids": ["eni-abc123"],
                }
            ]

    def test_cleanup_no_orphaned_sgs(self):
        """Test that cleanup does nothing when no orphaned SGs exist."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"

        mock_ec2 = MagicMock()
        mock_ec2.describe_security_groups.return_value = {"SecurityGroups": []}

        with (
            patch("boto3.client", return_value=mock_ec2),
            patch.object(StackManager, "_find_project_root", return_value=Path(".")),
        ):
            manager = StackManager(config)
            manager._cleanup_eks_security_groups("gco-us-east-1")

            mock_ec2.delete_security_group.assert_not_called()

    def test_cleanup_handles_api_errors_gracefully(self):
        """Test that cleanup doesn't raise on API errors."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"

        mock_ec2 = MagicMock()
        mock_ec2.describe_security_groups.side_effect = Exception("API error")

        with (
            patch("boto3.client", return_value=mock_ec2),
            patch.object(StackManager, "_find_project_root", return_value=Path(".")),
        ):
            manager = StackManager(config)
            # Should not raise
            manager._cleanup_eks_security_groups("gco-us-east-1")

    def test_cleanup_extracts_region_from_stack_name(self):
        """Test that cleanup correctly extracts region from stack name."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"

        mock_ec2 = MagicMock()
        mock_ec2.describe_security_groups.return_value = {"SecurityGroups": []}

        with (
            patch("boto3.client", return_value=mock_ec2) as mock_client,
            patch.object(StackManager, "_find_project_root", return_value=Path(".")),
        ):
            manager = StackManager(config)
            manager._cleanup_eks_security_groups("gco-eu-west-1")

            mock_client.assert_called_with("ec2", region_name="eu-west-1")

    def test_public_cleanup_iterates_regional_stacks(self):
        """Test that the public cleanup method iterates over regional stacks only."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"

        with (
            patch.object(
                StackManager,
                "list_stacks",
                return_value=[
                    "gco-global",
                    "gco-api-gateway",
                    "gco-monitoring",
                    "gco-us-east-1",
                    "gco-eu-west-1",
                ],
            ),
            patch.object(StackManager, "_cleanup_eks_security_groups") as mock_cleanup,
            patch.object(StackManager, "_find_project_root", return_value=Path(".")),
        ):
            manager = StackManager(config)
            manager.cleanup_eks_security_groups()

            # Should only clean up regional stacks, not global/api-gateway/monitoring
            assert mock_cleanup.call_count == 2
            mock_cleanup.assert_any_call("gco-us-east-1")
            mock_cleanup.assert_any_call("gco-eu-west-1")


class TestEksSgWatchdog:
    """
    Regression guards for the EKS security-group watchdog that runs
    alongside regional-stack destroy.

    Context: EKS creates ``eks-cluster-sg-<cluster-name>-*`` security
    groups owned by the EKS service (not CloudFormation). When the
    cluster resource deletes, the SG is supposed to GC with its cluster
    ENIs — but on EKS Auto Mode there's a window where the SG lingers
    after the cluster is gone, blocking the subsequent VPC delete with
    ``DependencyViolation``. Without our watchdog, CloudFormation sits in
    ``DELETE_IN_PROGRESS`` on the VPC for ~10 minutes polling its
    dependencies. The watchdog polls every 30s and reaps the SG as soon
    as it's safely deletable, unblocking the VPC delete immediately.
    """

    def _make_manager(self):
        """Minimal StackManager construction for orchestration tests."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"
        return StackManager(config)

    def test_watchdog_starts_daemon_thread_and_calls_cleanup(self):
        """The watchdog spawns a daemon thread that calls
        ``_cleanup_eks_security_groups`` on the given stack."""
        from threading import Event

        mgr = self._make_manager()

        calls: list[str] = []

        def fake_cleanup(stack_name, **_kwargs):
            calls.append(stack_name)

        stop = Event()
        with patch.object(mgr, "_cleanup_eks_security_groups", side_effect=fake_cleanup):
            thread = mgr._start_eks_sg_watchdog("gco-us-east-1", stop)
            # Thread must be started as a daemon so a hung watchdog can't
            # wedge interpreter shutdown.
            assert thread.is_alive()
            assert thread.daemon is True
            # Give the watchdog a tick to do its first call, then stop it.
            # The real interval is 30s; we assert against "at least one"
            # rather than busy-waiting for a full tick.
            import time as _t

            for _ in range(20):
                if calls:
                    break
                _t.sleep(0.05)
            stop.set()
            thread.join(timeout=2)

        assert calls and all(c == "gco-us-east-1" for c in calls)
        assert not thread.is_alive()

    def test_watchdog_stop_event_terminates_thread_promptly(self):
        """Setting ``stop_event`` must cause the thread to exit without
        waiting for the full 30-second poll cycle — otherwise destroy
        would hang waiting for the watchdog to notice shutdown."""
        from threading import Event

        mgr = self._make_manager()
        stop = Event()

        with patch.object(mgr, "_cleanup_eks_security_groups"):
            thread = mgr._start_eks_sg_watchdog("gco-us-east-1", stop)
            assert thread.is_alive()
            stop.set()
            thread.join(timeout=2)

        # Should have exited well within 2s despite the 30s sleep interval,
        # because Event.wait returns immediately on set().
        assert not thread.is_alive()

    def test_watchdog_survives_cleanup_exception(self):
        """A transient AWS error in one tick must not kill the watchdog
        thread. Without this guarantee a single throttled API call could
        disable the watchdog for the whole destroy window."""
        from threading import Event

        mgr = self._make_manager()
        first_call_done = Event()

        def flaky_cleanup(stack_name, **_kwargs):
            first_call_done.set()
            raise RuntimeError("simulated AWS throttle")

        stop = Event()
        with patch.object(mgr, "_cleanup_eks_security_groups", side_effect=flaky_cleanup):
            thread = mgr._start_eks_sg_watchdog("gco-us-east-1", stop)

            # Wait until the first (failing) call has occurred.
            assert first_call_done.wait(timeout=2), "watchdog never ticked"

            # The thread must STILL be alive even though the tick raised.
            # This is the invariant we care about: one flaky tick does not
            # kill the watchdog.
            assert thread.is_alive()

            stop.set()
            thread.join(timeout=5)

        assert not thread.is_alive()

    def test_destroy_orchestrated_starts_watchdog_per_regional_stack(self):
        """Each regional stack must get its own watchdog thread so the
        multi-region case doesn't rely on one watchdog polling every
        region's SG list."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"

        started_stacks: list[str] = []

        def fake_start_watchdog(self_ref, stack_name, stop_event, **_kwargs):
            started_stacks.append(stack_name)
            # Return a no-op thread that exits immediately when stop is set.
            from threading import Thread

            def _noop():
                stop_event.wait(timeout=60)

            t = Thread(target=_noop, daemon=True)
            t.start()
            return t

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "destroy", return_value=True),
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "_cleanup_backup_vault"),
            patch.object(StackManager, "_cleanup_eks_security_groups"),
            patch.object(
                StackManager,
                "_start_eks_sg_watchdog",
                autospec=True,
                side_effect=fake_start_watchdog,
            ),
        ):
            mock_list.return_value = [
                "gco-global",
                "gco-api-gateway",
                "gco-us-east-1",
                "gco-us-west-2",
                "gco-monitoring",
            ]
            mgr = StackManager(config)
            mgr.destroy_orchestrated(force=True)

        # Only regional stacks get a watchdog — globals and monitoring
        # don't have VPCs with EKS-owned SGs.
        assert set(started_stacks) == {"gco-us-east-1", "gco-us-west-2"}

    def test_destroy_orchestrated_final_cleanup_runs_after_regional_destroy(self):
        """After each regional destroy exits, a synchronous cleanup pass
        must run to catch anything the watchdog missed during the tail
        of the destroy. Otherwise a late-arriving orphan SG would still
        block the next destroy invocation."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "gco"

        final_cleanup_calls: list[str] = []

        def record_cleanup(self_ref, stack_name, **_kwargs):
            final_cleanup_calls.append(stack_name)

        # No-op watchdog: start and stop cleanly without recording cleanup.
        def fake_start_watchdog(self_ref, stack_name, stop_event, **_kwargs):
            from threading import Thread

            def _noop():
                stop_event.wait(timeout=60)

            t = Thread(target=_noop, daemon=True)
            t.start()
            return t

        with (
            patch("cli.stacks.deploy._detect_container_runtime", return_value="docker"),
            patch.object(StackManager, "list_stacks") as mock_list,
            patch.object(StackManager, "destroy", return_value=True),
            patch.object(StackManager, "_stack_exists_in_cloudformation", return_value=False),
            patch.object(StackManager, "_cleanup_backup_vault"),
            patch.object(
                StackManager,
                "_cleanup_eks_security_groups",
                autospec=True,
                side_effect=record_cleanup,
            ),
            patch.object(
                StackManager,
                "_start_eks_sg_watchdog",
                autospec=True,
                side_effect=fake_start_watchdog,
            ),
        ):
            mock_list.return_value = ["gco-global", "gco-us-east-1"]
            mgr = StackManager(config)
            mgr.destroy_orchestrated(force=True)

        # The synchronous final pass should hit gco-us-east-1 once. The
        # watchdog is mocked to a no-op, so this call is the orchestrator's.
        assert "gco-us-east-1" in final_cleanup_calls


class TestAutoMirrorOnDeploy:
    """StackManager auto-mirrors third-party images before a regional deploy.

    Covers the deploy hook (``_mirror_images_if_enabled``) and its region
    selection (``_mirror_target_regions``) with the mirror core mocked — no AWS,
    no Docker. The hook must: no-op when disabled, mirror a regional stack's own
    region, skip the named global/api-gateway/monitoring stacks, cover every
    regional region on ``--all``, and fail fast (raise) when an enabled mirror
    errors so the deploy never proceeds with images missing from ECR.
    """

    def _manager(self):
        from cli.stacks import StackManager

        # ``_mirror_target_regions`` derives the regional-stack prefix from
        # ``config.project_name`` (#139) — e.g. ``gco-us-east-1``. A bare
        # MagicMock would make project_name a Mock object, producing a
        # garbage prefix that never matches the stack name, so the mirror
        # would silently no-op. Pin it to the default project so the prefix
        # is the realistic ``gco-``.
        config = MagicMock()
        config.project_name = "gco"
        return StackManager(config)

    _ENABLED = {"enabled": True, "ecr_namespace": "gco/dockerhub"}
    _DISABLED = {"enabled": False, "ecr_namespace": "gco/dockerhub"}

    def test_disabled_is_noop(self):
        mgr = self._manager()
        with (
            patch("cli._image_mirror.read_mirror_config", return_value=self._DISABLED),
            patch("cli._image_mirror.mirror_images") as mock_mirror,
        ):
            mgr._mirror_images_if_enabled(stack_name="gco-us-east-1", all_stacks=False)
        mock_mirror.assert_not_called()

    def test_regional_stack_mirrors_its_region_and_forwards_run_tags(self):
        mgr = self._manager()
        run_tags = {"GcoLiveValidationRun": "run-123"}
        with (
            patch("cli._image_mirror.read_mirror_config", return_value=self._ENABLED),
            patch("cli._image_mirror.mirror_images") as mock_mirror,
        ):
            mgr._mirror_images_if_enabled(
                stack_name="gco-us-east-1",
                all_stacks=False,
                repository_tags=run_tags,
            )
        mock_mirror.assert_called_once()
        assert mock_mirror.call_args.args[0] == "us-east-1"
        assert mock_mirror.call_args.kwargs["ecr_namespace"] == "gco/dockerhub"
        assert mock_mirror.call_args.kwargs["repository_tags"] == run_tags

    def test_named_global_stack_skipped(self):
        mgr = self._manager()
        with (
            patch("cli._image_mirror.read_mirror_config", return_value=self._ENABLED),
            patch("cli._image_mirror.mirror_images") as mock_mirror,
        ):
            mgr._mirror_images_if_enabled(stack_name="gco-global", all_stacks=False)
        mock_mirror.assert_not_called()

    def test_all_stacks_mirrors_every_regional_region(self):
        mgr = self._manager()
        with (
            patch("cli._image_mirror.read_mirror_config", return_value=self._ENABLED),
            patch("cli._image_mirror.mirror_images") as mock_mirror,
            patch(
                "cli.config._load_cdk_json", return_value={"regional": ["us-east-1", "us-west-2"]}
            ),
        ):
            mgr._mirror_images_if_enabled(stack_name=None, all_stacks=True)
        assert [c.args[0] for c in mock_mirror.call_args_list] == ["us-east-1", "us-west-2"]

    def test_mirror_failure_aborts_before_cdk(self):
        mgr = self._manager()
        with (
            patch("cli._image_mirror.read_mirror_config", return_value=self._ENABLED),
            patch("cli._image_mirror.mirror_images", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError, match="Image mirror failed"),
        ):
            mgr._mirror_images_if_enabled(stack_name="gco-us-east-1", all_stacks=False)

    def test_target_regions_selection(self):
        mgr = self._manager()
        assert mgr._mirror_target_regions("gco-us-east-1", False) == ["us-east-1"]
        assert mgr._mirror_target_regions("gco-global", False) == []
        assert mgr._mirror_target_regions("gco-monitoring", False) == []
        with patch(
            "cli.config._load_cdk_json",
            return_value={"regional": ["us-east-1", "eu-west-1", "us-east-1"]},
        ):
            # Deduplicated, order-stable.
            assert mgr._mirror_target_regions(None, True) == ["us-east-1", "eu-west-1"]

    def test_regional_api_bridge_does_not_mirror_images(self):
        """Regional API bridges contain no Helm image consumers."""
        mgr = self._manager()
        assert mgr._mirror_target_regions("gco-regional-api-us-east-1", False) == []

    def test_bridge_with_marker_in_project_name_does_not_mirror_images(self):
        """Exact project scoping handles project names containing regional-api."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "foo-regional-api-bar"
        mgr = StackManager(config)
        assert (
            mgr._mirror_target_regions(
                "foo-regional-api-bar-regional-api-us-east-1",
                False,
            )
            == []
        )
        assert mgr._mirror_target_regions("foo-regional-api-bar-us-east-1", False) == ["us-east-1"]

    def test_non_gco_project_regional_stack_mirrors_its_region(self):
        """#139 regression: a non-``gco`` project's regional stack must still
        trigger the mirror.

        ``_mirror_target_regions`` -> ``_get_deploy_region`` must resolve the
        region from the project-scoped stack name (``acme-us-east-1``) rather
        than a hardcoded ``gco-`` prefix. The original bug returned ``None``
        for a non-``gco`` regional stack, so the mirror silently no-opped and
        the regional Volcano Helm install had no images to pull.
        """
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "acme"
        mgr = StackManager(config)
        with (
            patch(
                "cli._image_mirror.read_mirror_config",
                return_value={"enabled": True, "ecr_namespace": "acme/dockerhub"},
            ),
            patch("cli._image_mirror.mirror_images") as mock_mirror,
        ):
            mgr._mirror_images_if_enabled(stack_name="acme-us-east-1", all_stacks=False)
        mock_mirror.assert_called_once()
        assert mock_mirror.call_args.args[0] == "us-east-1"
        assert mock_mirror.call_args.kwargs["ecr_namespace"] == "acme/dockerhub"

    def test_non_gco_project_named_stacks_skipped(self):
        """#139 regression: named global/api-gateway/monitoring stacks for a
        non-``gco`` project are classified by suffix and skipped by the mirror
        (only regional stacks run the Helm install that needs it)."""
        from cli.stacks import StackManager

        config = MagicMock()
        config.project_name = "acme"
        mgr = StackManager(config)
        assert mgr._mirror_target_regions("acme-us-east-1", False) == ["us-east-1"]
        assert mgr._mirror_target_regions("acme-global", False) == []
        assert mgr._mirror_target_regions("acme-api-gateway", False) == []
        assert mgr._mirror_target_regions("acme-monitoring", False) == []


class TestStackExistsInCloudFormation:
    """Directly exercise the existence check that gates destroy success.

    Regression for the false-success bug: a DELETE_FAILED (or
    DELETE_IN_PROGRESS) stack still exists and must report present, so a
    failed ``cdk destroy`` is not reconciled into a "destroyed successfully".
    Only DELETE_COMPLETE (or a missing stack) counts as gone.
    """

    def _check(self, status=None, raises=False):
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"
        manager = StackManager(config)
        fake_cfn = MagicMock()
        if raises:
            fake_cfn.describe_stacks.side_effect = ClientError(
                {
                    "Error": {
                        "Code": "ValidationError",
                        "Message": "Stack gco-us-east-1 does not exist",
                    }
                },
                "DescribeStacks",
            )
        else:
            fake_cfn.describe_stacks.return_value = {
                "Stacks": [
                    {
                        "StackName": "gco-us-east-1",
                        "StackId": (
                            "arn:aws:cloudformation:us-east-1:123456789012:"
                            "stack/gco-us-east-1/regional-id"
                        ),
                        "StackStatus": status,
                    }
                ]
            }
        with (
            patch.object(StackManager, "_get_destroy_region", return_value="us-east-1"),
            patch("boto3.client", return_value=fake_cfn),
        ):
            return manager._stack_exists_in_cloudformation("gco-us-east-1")

    def test_create_complete_is_present(self):
        assert self._check("CREATE_COMPLETE") is True

    def test_update_complete_is_present(self):
        assert self._check("UPDATE_COMPLETE") is True

    def test_delete_failed_is_present(self):
        # The bug: a stack that failed to delete is still very much present.
        assert self._check("DELETE_FAILED") is True

    def test_delete_in_progress_is_present(self):
        assert self._check("DELETE_IN_PROGRESS") is True

    def test_delete_complete_is_absent(self):
        assert self._check("DELETE_COMPLETE") is False

    def test_missing_stack_is_absent(self):
        assert self._check(raises=True) is False


class TestDestroyReconciliationDeleteFailed:
    """destroy() must surface failure (not success) when the stack is DELETE_FAILED."""

    def test_destroy_reports_failure_when_stack_delete_failed(self):
        """cdk exits non-zero and CFN still has the stack in DELETE_FAILED.

        Uses the REAL _stack_exists_in_cloudformation (boto3 mocked) so this
        would have caught the original false-success bug end to end.
        """
        from cli.stacks import StackManager

        config = MagicMock()
        config.api_gateway_region = "us-east-2"
        fake_cfn = MagicMock()
        fake_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackName": "gco-us-east-1",
                    "StackId": (
                        "arn:aws:cloudformation:us-east-1:123456789012:"
                        "stack/gco-us-east-1/regional-id"
                    ),
                    "StackStatus": "DELETE_FAILED",
                }
            ]
        }

        with (
            patch.object(StackManager, "_run_cdk") as mock_run,
            patch.object(StackManager, "_get_destroy_region", return_value="us-east-1"),
            patch("boto3.client", return_value=fake_cfn),
        ):
            mock_run.return_value = MagicMock(returncode=1)  # cdk destroy failed

            manager = StackManager(config)
            result = manager.destroy(stack_name="gco-us-east-1", force=True)

        assert result is False


class TestCdkToolchainPreflight:
    """Preflight guard: infra ops raise an actionable ``CdkToolchainError``
    when the CDK Python toolchain (aws-cdk-lib / cdk-nag) isn't importable,
    instead of a cryptic ImportError from the ``python3 app.py`` synth
    subprocess.

    Regression coverage for the out-of-the-box failure where a base
    ``uvx`` / ``pip`` install of ``gco-cli`` (no ``[cdk]`` extra) runs
    ``deploy`` / ``synth`` / ``list`` and the CDK subprocess dies importing
    ``aws_cdk``.
    """

    @staticmethod
    def _find_spec_missing(*missing):
        """A ``find_spec`` side effect: ``None`` for the named modules, a
        truthy sentinel for everything else."""

        def _side_effect(name, *args, **kwargs):
            return None if name in missing else object()

        return _side_effect

    def test_missing_toolchain_raises_actionable_error(self):
        from cli.stacks import CdkToolchainError, StackManager

        manager = StackManager(MagicMock())

        with (
            patch(
                "importlib.util.find_spec",
                side_effect=self._find_spec_missing("aws_cdk", "cdk_nag"),
            ),
            pytest.raises(CdkToolchainError) as exc,
        ):
            manager._ensure_cdk_toolchain()

        msg = str(exc.value)
        assert "aws_cdk" in msg
        assert "cdk_nag" in msg
        assert "[cdk]" in msg  # names the extra to install
        assert "pip install" in msg  # actionable install hint

    def test_partial_missing_toolchain_raises(self):
        from cli.stacks import CdkToolchainError, StackManager

        manager = StackManager(MagicMock())

        # Only cdk_nag missing (aws_cdk present) must still raise.
        with (
            patch(
                "importlib.util.find_spec",
                side_effect=self._find_spec_missing("cdk_nag"),
            ),
            pytest.raises(CdkToolchainError, match="cdk_nag"),
        ):
            manager._ensure_cdk_toolchain()

    def test_present_toolchain_passes(self):
        from cli.stacks import StackManager

        manager = StackManager(MagicMock())

        with patch(
            "importlib.util.find_spec",
            side_effect=self._find_spec_missing(),  # nothing missing
        ):
            assert manager._ensure_cdk_toolchain() is None

    def test_run_cdk_preflights_before_spawning_cdk(self):
        """``_run_cdk`` must raise the toolchain error BEFORE spawning cdk."""
        from cli.stacks import CdkToolchainError, StackManager

        manager = StackManager(MagicMock())

        with (
            patch("subprocess.run") as mock_run,
            patch(
                "importlib.util.find_spec",
                side_effect=self._find_spec_missing("aws_cdk", "cdk_nag"),
            ),
            pytest.raises(CdkToolchainError),
        ):
            manager._run_cdk(["list"], capture_output=True)

        mock_run.assert_not_called()
