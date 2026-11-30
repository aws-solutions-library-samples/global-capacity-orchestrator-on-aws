"""Tests for the managed deployment-config engine and its CLI/MCP veneers.
Managed deployment-config engine (`cli/managed_config.py`) and its veneers:
writable-config resolution (installed-mode refusal), result-only validation
incl. the repair path, idempotent no-ops, atomic writes preserving
comments/order/mode/trailing-newline, flat and nested scalar keys (Region roles
plus all five Bedrock model defaults and Codex reasoning effort) with sibling
preservation, `gco.cli.managed_config` audit lines, full `gco stacks regions` /
`gco stacks bedrock` CliRunner coverage, and all eleven
`GCO_ENABLE_CONFIG_MANAGEMENT`-gated MCP tools (registration + argv).

Covers the three layers introduced for issue #221:

* ``cli/managed_config.py`` — the engine: writable-config resolution,
  result-only validation (including the repair path), idempotent no-ops,
  atomic writes that preserve comments/order/mode/trailing-newline, nested
  scalar paths, the uniform :class:`ChangeReport`, and
  ``gco.cli.managed_config`` audit lines.
* ``gco stacks regions`` and ``gco stacks bedrock`` — the Click veneers.
* The ``GCO_ENABLE_CONFIG_MANAGEMENT`` MCP family — absent by default,
  registered under its opt-in flag, and shelling to documented CLI argv.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import os
import re
import stat
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

import gco_mcp.run_mcp as run_mcp
from cli.main import cli
from cli.managed_config import (
    CAPACITY_ADVISOR_DEFAULT_MODEL,
    CLAUDE_CODE_DEFAULT_MODEL,
    CODEX_DEFAULT_MODEL,
    CODEX_REASONING_EFFORT,
    DEPLOYMENT_REGION_SCALARS,
    MISSION_DEFAULT_MODEL,
    OPENCODE_DEFAULT_MODEL,
    REGIONAL_DEPLOYMENT_REGIONS,
    ChangeReport,
    ManagedConfigError,
    add_deployment_region,
    get_bedrock_model_status,
    get_deployment_regions_status,
    remove_deployment_region,
    set_capacity_advisor_default_model,
    set_claude_code_default_model,
    set_codex_default_model,
    set_codex_reasoning_effort,
    set_deployment_region_role,
    set_mission_default_model,
    set_opencode_default_model,
)

REGION_TOOLS = (
    "list_deployment_regions",
    "add_deployment_region",
    "remove_deployment_region",
    "set_deployment_region",
    "set_eks_endpoint_access",
    "set_mission_default_model",
    "set_capacity_advisor_default_model",
    "set_claude_code_default_model",
    "set_codex_default_model",
    "set_codex_reasoning_effort",
    "set_opencode_default_model",
)

BASE_CONFIG: dict = {
    "app": "python3 app.py",
    "context": {
        "_comment_deployment_regions": "where each stack class deploys",
        "deployment_regions": {
            "global": "us-east-2",
            "api_gateway": "us-east-2",
            "monitoring": "us-east-2",
            "regional": ["us-east-1"],
        },
        "bedrock": {
            "mission_default_model_id": "global.anthropic.claude-opus-5",
            "capacity_advisor_default_model_id": "global.anthropic.claude-opus-5",
            "claude_code_default_model_id": "global.anthropic.claude-opus-5",
            "codex_default_model_id": "global.openai.gpt-5.6-sol",
            "codex": {"reasoning_effort": "xhigh"},
            "opencode_default_model_id": "global.moonshotai.kimi-k3",
            "generation_reasoning": {"effort": "high"},
        },
        "project_name": "gco",
    },
}


@pytest.fixture
def cdk_json(tmp_path: Path) -> Path:
    """A realistic cdk.json fixture (comment key first, trailing newline)."""
    path = tmp_path / "cdk.json"
    path.write_text(json.dumps(BASE_CONFIG, indent=2) + "\n", encoding="utf-8")
    return path


# How long the cross-process tests wait for a spawned child to start, finish
# or reach the lock. It bounds failure time only: a spawned child imports the
# CLI before it can signal, which takes seconds under xdist load.
_CHILD_PROCESS_WAIT_SECONDS = 60.0


def _hold_config_lock_worker(path: str, ready: Any, release: Any) -> None:
    """Process target that holds the shared directory lock until released.

    The parent always sets ``release``; the bound only ends an orphaned holder,
    and it outlasts every wait the parent makes while the lock is held.
    """
    from cli.stacks import _config_mutation_lock

    with _config_mutation_lock(Path(path)):
        ready.set()
        release.wait(5 * _CHILD_PROCESS_WAIT_SECONDS)


class _LockWaitSignal(logging.Handler):
    """Set an event when ``cli.stacks`` reports waiting for the config lock."""

    def __init__(self, event: Any) -> None:
        super().__init__(logging.WARNING)
        self._event = event

    def emit(self, record: logging.LogRecord) -> None:
        if "configuration lock" in record.getMessage():
            self._event.set()


def _add_region_worker(
    path: str, started: Any, result_queue: Any, waiting: Any | None = None
) -> None:
    """Process target that reports whether a managed update completed.

    ``waiting`` is set when the writer finds the configuration lock held and
    starts waiting for it.
    """
    if waiting is not None:
        logging.getLogger("cli.stacks").addHandler(_LockWaitSignal(waiting))
    started.set()
    try:
        add_deployment_region("us-west-2", config_path=path)
    except BaseException as exc:  # pragma: no cover - returned to parent
        result_queue.put((False, f"{type(exc).__name__}: {exc}"))
    else:
        result_queue.put((True, ""))


# =============================================================================
# Engine: resolution
# =============================================================================


class TestEngineResolution:
    def test_explicit_path_must_exist(self, tmp_path: Path):
        with pytest.raises(ManagedConfigError, match="does not exist"):
            get_deployment_regions_status(config_path=tmp_path / "missing.json")

    def test_no_cdk_json_found_names_the_remedies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A cdk.json in a parent is not read: the working directory has none."""
        (tmp_path / "cdk.json").write_text(json.dumps(BASE_CONFIG), encoding="utf-8")
        (tmp_path / "sub").mkdir()
        monkeypatch.chdir(tmp_path / "sub")
        with pytest.raises(ManagedConfigError) as excinfo:
            get_deployment_regions_status()
        message = str(excinfo.value)
        assert message.startswith("cdk.json not found in the current directory. ")
        assert "Run from a GCO checkout's root" in message
        assert "--config-path" in message
        assert "uvx/pip" in message

    def test_default_resolution_uses_the_working_directorys_cdk_json(
        self, cdk_json: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.chdir(cdk_json.parent)
        status = get_deployment_regions_status()
        assert status["config_path"] == str(Path.cwd() / "cdk.json")


# =============================================================================
# Engine: validation of the result (and only the result)
# =============================================================================


class TestEngineValidation:
    def test_unknown_region_rejected_without_write(self, cdk_json: Path):
        before = cdk_json.read_bytes()
        with pytest.raises(ManagedConfigError, match="Invalid region 'xx-bogus-9'"):
            add_deployment_region("xx-bogus-9", config_path=cdk_json)
        assert cdk_json.read_bytes() == before

    def test_cross_partition_add_rejected(self, cdk_json: Path):
        with pytest.raises(ManagedConfigError, match="single AWS partition"):
            add_deployment_region("cn-north-1", config_path=cdk_json)

    def test_removing_last_region_yields_a_control_plane_only_topology(self, cdk_json: Path):
        """An empty workload list is valid: only the control-plane stacks remain."""
        report = remove_deployment_region("us-east-1", config_path=cdk_json)
        assert report.changed is True
        status = get_deployment_regions_status(config_path=cdk_json)
        assert status["regional"] == []
        assert status["partition"] == "aws"
        assert "partition_error" not in status

    def test_non_list_regional_value_rejected(self, cdk_json: Path):
        document = json.loads(cdk_json.read_text(encoding="utf-8"))
        document["context"]["deployment_regions"]["regional"] = "us-east-1"
        cdk_json.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(ManagedConfigError, match="must be a JSON array"):
            add_deployment_region("us-west-2", config_path=cdk_json)

    def test_malformed_json_refused(self, tmp_path: Path):
        path = tmp_path / "cdk.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(ManagedConfigError, match="not valid JSON"):
            add_deployment_region("us-west-2", config_path=path)

    def test_missing_context_refused(self, tmp_path: Path):
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps({"app": "x"}), encoding="utf-8")
        with pytest.raises(
            ManagedConfigError, match=re.escape("does not look like a GCO cdk.json")
        ):
            add_deployment_region("us-west-2", config_path=path)

    def test_container_wrong_type_refused(self, tmp_path: Path):
        path = tmp_path / "cdk.json"
        path.write_text(
            json.dumps({"context": {"deployment_regions": ["not", "a", "dict"]}}),
            encoding="utf-8",
        )
        with pytest.raises(ManagedConfigError, match="must be a JSON object"):
            add_deployment_region("us-west-2", config_path=path)

    def test_leaf_wrong_type_refused(self, tmp_path: Path):
        path = tmp_path / "cdk.json"
        path.write_text(
            json.dumps({"context": {"deployment_regions": {"regional": "us-east-1"}}}),
            encoding="utf-8",
        )
        with pytest.raises(ManagedConfigError, match="must be a JSON array"):
            add_deployment_region("us-west-2", config_path=path)

    def test_absent_container_starts_from_effective_default(self, tmp_path: Path):
        # No deployment_regions key at all: the effective default regional
        # list is ["us-east-1"]; an add materializes only the managed leaf.
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps({"context": {"project_name": "gco"}}), encoding="utf-8")
        report = add_deployment_region("us-west-2", config_path=path)
        assert report.old == ("us-east-1",)
        assert report.new == ("us-east-1", "us-west-2")
        written = json.loads(path.read_text(encoding="utf-8"))
        assert written["context"]["deployment_regions"] == {"regional": ["us-east-1", "us-west-2"]}
        # Sibling scalars stay unmaterialized (reader defaults keep applying).
        assert "global" not in written["context"]["deployment_regions"]


# =============================================================================
# Engine: idempotency
# =============================================================================


class TestEngineIdempotency:
    def test_re_adding_present_region_is_reported_noop(self, cdk_json: Path):
        before = cdk_json.read_bytes()
        report = add_deployment_region("us-east-1", config_path=cdk_json)
        assert report.changed is False
        assert report.old == report.new == ("us-east-1",)
        assert "already present" in report.summary()
        assert cdk_json.read_bytes() == before  # no write at all

    def test_removing_absent_region_is_reported_noop(self, cdk_json: Path):
        before = cdk_json.read_bytes()
        report = remove_deployment_region("eu-west-1", config_path=cdk_json)
        assert report.changed is False
        assert "not present" in report.summary()
        assert cdk_json.read_bytes() == before


# =============================================================================
# Engine: write mechanics
# =============================================================================


class TestEngineWriteMechanics:
    def test_comments_order_and_newline_survive(self, cdk_json: Path):
        report = add_deployment_region("us-west-2", config_path=cdk_json)
        assert isinstance(report, ChangeReport)
        assert report.changed is True
        raw = cdk_json.read_text(encoding="utf-8")
        written = json.loads(raw)
        keys = list(written["context"])
        assert keys[0] == "_comment_deployment_regions"  # placement preserved
        assert keys == list(BASE_CONFIG["context"])  # full order preserved
        assert raw.endswith("\n") and not raw.endswith("\n\n")
        assert written["context"]["deployment_regions"]["regional"] == [
            "us-east-1",
            "us-west-2",
        ]

    def test_writes_the_shared_cdk_json_format(self, tmp_path: Path):
        """The engine and the feature toggles store one format, newline included."""
        from cli.stacks import serialize_cdk_json

        path = tmp_path / "cdk.json"
        path.write_text(json.dumps(BASE_CONFIG, indent=2), encoding="utf-8")
        add_deployment_region("us-west-2", config_path=path)
        raw = path.read_bytes()
        assert raw == serialize_cdk_json(json.loads(raw))
        assert raw.endswith(b"}\n")

    def test_non_ascii_comments_survive_as_utf8(self, tmp_path: Path):
        """Changing one Region must not rewrite documentation into \\uXXXX escapes.

        The real cdk.json documents itself with em dashes and arrows; a write
        that re-encodes them buries the actual change in encoding churn. The
        comment line must come back byte-identical after an unrelated edit.
        """
        import copy

        config = copy.deepcopy(BASE_CONFIG)
        comment = (
            "region roles \u2014 see docs/CUSTOMIZATION.md \u2192 R\u00e9gions \u30c6\u30b9\u30c8"
        )
        config["context"]["_comment_deployment_regions"] = comment
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        comment_line_before = next(
            line
            for line in path.read_bytes().splitlines()
            if b"_comment_deployment_regions" in line
        )

        report = add_deployment_region("us-west-2", config_path=path)

        assert report.changed is True
        raw = path.read_bytes()
        comment_line_after = next(
            line for line in raw.splitlines() if b"_comment_deployment_regions" in line
        )
        assert comment_line_after == comment_line_before
        assert b"\\u2014" not in raw  # no escape churn anywhere in the file
        assert comment.encode("utf-8") in raw  # still literal UTF-8 on disk
        written = json.loads(raw.decode("utf-8"))
        assert written["context"]["_comment_deployment_regions"] == comment
        assert written["context"]["deployment_regions"]["regional"] == [
            "us-east-1",
            "us-west-2",
        ]

    def test_non_ascii_noop_leaves_file_byte_identical(self, tmp_path: Path):
        """The idempotent no-op guarantee holds for files with UTF-8 comments."""
        import copy

        config = copy.deepcopy(BASE_CONFIG)
        config["context"]["_comment_deployment_regions"] = (
            "d\u00e9j\u00e0 configur\u00e9 \u2014 \u2713"
        )
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        before = path.read_bytes()

        report = add_deployment_region("us-east-1", config_path=path)

        assert report.changed is False
        assert path.read_bytes() == before

    def test_file_mode_preserved(self, cdk_json: Path):
        os.chmod(cdk_json, 0o600)
        add_deployment_region("us-west-2", config_path=cdk_json)
        assert stat.S_IMODE(cdk_json.stat().st_mode) == 0o600

    @pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
    def test_symlinked_config_updates_its_target(self, tmp_path: Path):
        """An edit through a symlinked cdk.json rewrites the file it points at."""
        real = tmp_path / "deployments" / "cdk.json"
        real.parent.mkdir()
        real.write_text(json.dumps(BASE_CONFIG, indent=2) + "\n", encoding="utf-8")
        os.chmod(real, 0o640)
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        link = checkout / "cdk.json"
        link.symlink_to(real)

        report = add_deployment_region("us-west-2", config_path=link)

        assert report.changed is True
        assert link.is_symlink() and link.resolve() == real.resolve()
        written = json.loads(real.read_text(encoding="utf-8"))
        assert written["context"]["deployment_regions"]["regional"] == ["us-east-1", "us-west-2"]
        assert stat.S_IMODE(real.stat().st_mode) == 0o640
        assert sorted(path.name for path in checkout.iterdir()) == ["cdk.json"]
        assert sorted(path.name for path in real.parent.iterdir()) == ["cdk.json"]

    @pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
    def test_symlinked_config_needs_a_writable_target_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The replacement is created next to the real file, so its directory decides."""
        import cli.managed_config as managed_config

        real = tmp_path / "deployments" / "cdk.json"
        real.parent.mkdir()
        real.write_text(json.dumps(BASE_CONFIG, indent=2) + "\n", encoding="utf-8")
        link = tmp_path / "cdk.json"
        link.symlink_to(real)
        read_only = real.parent.resolve()
        real_access = os.access
        monkeypatch.setattr(
            managed_config.os,
            "access",
            lambda path, mode: Path(path) != read_only and real_access(path, mode),
        )

        with pytest.raises(ManagedConfigError, match="directory is read-only"):
            add_deployment_region("us-west-2", config_path=link)

    @pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
    def test_lock_key_is_the_real_files_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A link and its target are one cdk.json, so they take one lock."""
        from cli import stacks

        real = tmp_path / "deployments" / "cdk.json"
        real.parent.mkdir()
        real.write_text("{}", encoding="utf-8")
        link = tmp_path / "cdk.json"
        link.symlink_to(real)
        keys: list[Path] = []

        @contextlib.contextmanager
        def record(lock_key: Path):
            keys.append(lock_key)
            yield

        monkeypatch.setattr(stacks.cdk_json, "_config_process_lock", record)
        with stacks._config_mutation_lock(link):
            pass
        with stacks._config_mutation_lock(real):
            pass

        assert keys == [real.parent.resolve(), real.parent.resolve()]

    @pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
    def test_atomic_restore_through_symlink_keeps_the_link(self, tmp_path: Path):
        """The destroy-time byte restore writes the target, not over the link."""
        from cli.stacks import _atomic_write_bytes

        real = tmp_path / "deployments" / "cdk.json"
        real.parent.mkdir()
        real.write_bytes(b"{}\n")
        link = tmp_path / "cdk.json"
        link.symlink_to(real)

        _atomic_write_bytes(link, b'{"context": {}}\n', mode=0o600)

        assert link.is_symlink()
        assert real.read_bytes() == b'{"context": {}}\n'
        assert stat.S_IMODE(real.stat().st_mode) == 0o600
        assert sorted(path.name for path in real.parent.iterdir()) == ["cdk.json"]

    def test_read_only_target_refused_with_guidance(self, cdk_json: Path):
        os.chmod(cdk_json, 0o444)
        try:
            with pytest.raises(ManagedConfigError, match="uvx/pip"):
                add_deployment_region("us-west-2", config_path=cdk_json)
        finally:
            os.chmod(cdk_json, 0o644)

    def test_change_report_summary_names_transition(self, cdk_json: Path):
        report = add_deployment_region("us-west-2", config_path=cdk_json)
        summary = report.summary()
        assert "deployment_regions.regional" in summary
        assert "us-west-2" in summary
        assert str(cdk_json) in summary

    def test_concurrent_updates_do_not_lose_each_other(
        self, cdk_json: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The lock covers load through replace, not just the final write."""
        import threading
        import time

        import cli.managed_config as managed_config

        original_load = managed_config._load_document

        def slow_load(path: Path):
            loaded = original_load(path)
            # Release the GIL after reading. Without transaction locking, both
            # workers deterministically read the same pre-update document and
            # the last replace loses the other worker's Region.
            time.sleep(0.05)
            return loaded

        monkeypatch.setattr(managed_config, "_load_document", slow_load)
        start = threading.Barrier(3)
        errors: list[BaseException] = []

        def add(region: str) -> None:
            start.wait()
            try:
                add_deployment_region(region, config_path=cdk_json)
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        workers = [
            threading.Thread(target=add, args=(region,)) for region in ("us-west-1", "us-west-2")
        ]
        for worker in workers:
            worker.start()
        start.wait()
        for worker in workers:
            worker.join(timeout=5)

        assert all(not worker.is_alive() for worker in workers)
        assert errors == []
        regional = json.loads(cdk_json.read_text(encoding="utf-8"))["context"][
            "deployment_regions"
        ]["regional"]
        assert regional[0] == "us-east-1"
        assert set(regional[1:]) == {"us-west-1", "us-west-2"}

    def test_process_update_waits_for_shared_lock(self, cdk_json: Path):
        """The advisory lock coordinates separate CLI/MCP processes."""
        import multiprocessing
        import queue
        import time

        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        release = context.Event()
        started = context.Event()
        waiting = context.Event()
        result_queue = context.Queue()
        holder = context.Process(
            target=_hold_config_lock_worker,
            args=(str(cdk_json), ready, release),
        )
        writer = context.Process(
            target=_add_region_worker,
            args=(str(cdk_json), started, result_queue, waiting),
        )

        holder.start()
        try:
            assert ready.wait(_CHILD_PROCESS_WAIT_SECONDS), "lock-holder process did not start"
            writer.start()
            assert started.wait(_CHILD_PROCESS_WAIT_SECONDS), "writer process did not start"
            deadline = time.monotonic() + _CHILD_PROCESS_WAIT_SECONDS
            while not waiting.wait(0.05):
                assert result_queue.empty(), "writer bypassed the held cross-process lock"
                assert time.monotonic() < deadline, "writer never waited for the held lock"
            # Waiting on the held lock, the writer cannot have written or reported.
            with pytest.raises(queue.Empty):
                result_queue.get(timeout=0.5)
            assert holder.is_alive(), "holder released the lock before the check"
            assert get_deployment_regions_status(config_path=cdk_json)["regional"] == ["us-east-1"]
        finally:
            release.set()
            holder.join(timeout=_CHILD_PROCESS_WAIT_SECONDS)
            writer.join(timeout=_CHILD_PROCESS_WAIT_SECONDS)

        assert holder.exitcode == 0
        assert writer.exitcode == 0
        # Released, the writer completes the update it was waiting to make.
        assert result_queue.get(timeout=_CHILD_PROCESS_WAIT_SECONDS) == (True, "")
        assert get_deployment_regions_status(config_path=cdk_json)["regional"] == [
            "us-east-1",
            "us-west-2",
        ]

    @pytest.mark.skipif(os.name == "nt", reason="requires POSIX directory flock semantics")
    def test_posix_process_update_obeys_config_lock_timeout(
        self, cdk_json: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A live holder cannot block another POSIX config writer indefinitely."""
        import multiprocessing

        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        release = context.Event()
        started = context.Event()
        result_queue = context.Queue()
        holder = context.Process(
            target=_hold_config_lock_worker,
            args=(str(cdk_json), ready, release),
        )
        writer = context.Process(
            target=_add_region_worker,
            args=(str(cdk_json), started, result_queue),
        )
        monkeypatch.setenv("GCO_CONFIG_LOCK_TIMEOUT_SECONDS", "0.2")

        holder.start()
        try:
            assert ready.wait(_CHILD_PROCESS_WAIT_SECONDS), "lock-holder process did not start"
            writer.start()
            assert started.wait(_CHILD_PROCESS_WAIT_SECONDS), "writer process did not start"
            # With a 0.2 s lock timeout the writer gives up long before this bound.
            writer.join(timeout=_CHILD_PROCESS_WAIT_SECONDS)
            assert not writer.is_alive(), "writer ignored the configured lock timeout"
            assert writer.exitcode == 0
            succeeded, error = result_queue.get(timeout=_CHILD_PROCESS_WAIT_SECONDS)
            assert succeeded is False
            assert "ManagedConfigError" in error
            assert "Timed out" in error
            assert "GCO_CONFIG_LOCK_TIMEOUT_SECONDS" in error
            assert holder.is_alive(), "holder released the lock before the timeout was observed"
        finally:
            release.set()
            holder.join(timeout=_CHILD_PROCESS_WAIT_SECONDS)
            writer.join(timeout=_CHILD_PROCESS_WAIT_SECONDS)

        assert holder.exitcode == 0
        assert get_deployment_regions_status(config_path=cdk_json)["regional"] == ["us-east-1"]

    def test_windows_config_lock_uses_stable_sidecar_and_is_reentrant(self, cdk_json: Path):
        """Windows serializes on one persistent file without relocking nested calls."""
        from cli import stacks

        lock_path = cdk_json.parent / stacks._CONFIG_LOCK_FILENAME
        events: list[tuple[str, str, bool]] = []

        def acquire(lock_file: Any, *, exclusive: bool, purpose: str) -> None:
            assert purpose == "configuration"
            events.append(("acquire", str(lock_file.name), exclusive))

        def release(lock_file: Any) -> None:
            events.append(("release", str(lock_file.name), True))

        with (
            patch.object(stacks.cdk_json.os, "name", "nt"),
            patch.object(stacks.cdk_json, "_acquire_file_lock", side_effect=acquire),
            patch.object(stacks.cdk_json, "_release_file_lock", side_effect=release),
            stacks._config_mutation_lock(cdk_json),
            stacks._config_mutation_lock(cdk_json),
        ):
            assert events == [("acquire", str(lock_path), True)]

        assert events == [
            ("acquire", str(lock_path), True),
            ("release", str(lock_path), True),
        ]
        assert lock_path.is_file()

    def test_windows_config_lock_acquisition_failure_closes_handle_and_resets_state(
        self, cdk_json: Path
    ):
        """A failed OS lock cannot leak a handle or leave false reentrant state."""
        from cli import stacks

        failed_handles: list[Any] = []
        successful_acquisitions: list[str] = []

        def fail_acquisition(lock_file: Any, *, exclusive: bool, purpose: str) -> None:
            assert exclusive is True
            assert purpose == "configuration"
            failed_handles.append(lock_file)
            raise TimeoutError("configuration lock contention")

        def acquire(lock_file: Any, *, exclusive: bool, purpose: str) -> None:
            assert exclusive is True
            assert purpose == "configuration"
            successful_acquisitions.append(str(lock_file.name))

        with (
            patch.object(stacks.cdk_json.os, "name", "nt"),
            patch.object(stacks.cdk_json, "_acquire_file_lock", side_effect=fail_acquisition),
            pytest.raises(stacks.ConfigMutationLockError, match="configuration lock contention"),
            stacks._config_mutation_lock(cdk_json),
        ):
            pass

        assert len(failed_handles) == 1
        assert failed_handles[0].closed

        with (
            patch.object(stacks.cdk_json.os, "name", "nt"),
            patch.object(stacks.cdk_json, "_acquire_file_lock", side_effect=acquire),
            patch.object(stacks.cdk_json, "_release_file_lock"),
            stacks._config_mutation_lock(cdk_json),
        ):
            pass

        assert successful_acquisitions == [str(cdk_json.parent / stacks._CONFIG_LOCK_FILENAME)]

    def test_feature_writer_participates_in_same_transaction(
        self, cdk_json: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A legacy feature toggle cannot overwrite a managed config edit."""
        import threading
        import time

        import cli.managed_config as managed_config
        from cli import stacks

        original_load = managed_config._load_document
        managed_loaded = threading.Event()
        release_managed = threading.Event()
        errors: list[BaseException] = []

        def paused_load(path: Path):
            loaded = original_load(path)
            managed_loaded.set()
            if not release_managed.wait(5):
                raise TimeoutError("test did not release managed writer")
            return loaded

        monkeypatch.setattr(managed_config, "_load_document", paused_load)
        monkeypatch.setattr(stacks.feature_toggles, "_find_cdk_json", lambda: cdk_json)

        def managed_writer() -> None:
            try:
                add_deployment_region("us-west-2", config_path=cdk_json)
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        def feature_writer() -> None:
            try:
                stacks._update_feature_config(
                    "my_feature",
                    {"enabled": True},
                    {"enabled": False},
                )
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        managed_thread = threading.Thread(target=managed_writer)
        feature_thread = threading.Thread(target=feature_writer)
        managed_thread.start()
        assert managed_loaded.wait(5)
        feature_thread.start()
        time.sleep(0.1)
        assert feature_thread.is_alive(), "feature writer bypassed the shared lock"
        release_managed.set()
        managed_thread.join(timeout=5)
        feature_thread.join(timeout=5)

        assert not managed_thread.is_alive()
        assert not feature_thread.is_alive()
        assert errors == []
        document = json.loads(cdk_json.read_text(encoding="utf-8"))
        assert document["context"]["deployment_regions"]["regional"] == [
            "us-east-1",
            "us-west-2",
        ]
        assert document["context"]["my_feature"]["enabled"] is True


# =============================================================================
# Engine: repair path (validate the result, not the starting state)
# =============================================================================


class TestEngineRepair:
    def test_bogus_entry_can_be_removed_from_broken_config(self, tmp_path: Path):
        broken = json.loads(json.dumps(BASE_CONFIG))
        broken["context"]["deployment_regions"]["regional"] = ["us-east-1", "xx-typo-1"]
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps(broken, indent=2), encoding="utf-8")

        report = remove_deployment_region("xx-typo-1", config_path=path)
        assert report.changed is True
        assert report.new == ("us-east-1",)
        assert get_deployment_regions_status(config_path=path)["partition"] == "aws"


# =============================================================================
# Engine: status
# =============================================================================


class TestEngineStatus:
    def test_effective_defaults_when_keys_absent(self, tmp_path: Path):
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps({"context": {}}), encoding="utf-8")
        status = get_deployment_regions_status(config_path=path)
        assert status["global"] == "us-east-2"
        assert status["api_gateway"] == "us-east-2"
        assert status["monitoring"] == "us-east-2"
        assert status["regional"] == ["us-east-1"]
        assert status["partition"] == "aws"

    def test_broken_config_reports_partition_error(self, tmp_path: Path):
        broken = json.loads(json.dumps(BASE_CONFIG))
        broken["context"]["deployment_regions"]["regional"] = ["us-east-1", "xx-typo-1"]
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps(broken), encoding="utf-8")
        status = get_deployment_regions_status(config_path=path)
        assert status["partition"] is None
        assert "xx-typo-1" in status["partition_error"]


# =============================================================================
# Engine: audit logging
# =============================================================================


class TestEngineAudit:
    LOGGER = "gco.cli.managed_config"

    def test_write_logs_info(self, cdk_json: Path, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.INFO, logger=self.LOGGER):
            add_deployment_region("us-west-2", config_path=cdk_json)
        line = next(r for r in caplog.records if "managed-config write" in r.getMessage())
        message = line.getMessage()
        assert "key=deployment_regions.regional" in message
        assert "action=add" in message
        assert "value=us-west-2" in message

    def test_noop_logs_info(self, cdk_json: Path, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.INFO, logger=self.LOGGER):
            add_deployment_region("us-east-1", config_path=cdk_json)
        assert any("managed-config no-op" in r.getMessage() for r in caplog.records)

    def test_refusal_logs_warning(self, cdk_json: Path, caplog: pytest.LogCaptureFixture):
        with (
            caplog.at_level(logging.WARNING, logger=self.LOGGER),
            pytest.raises(ManagedConfigError),
        ):
            add_deployment_region("xx-bogus-9", config_path=cdk_json)
        refused = [r for r in caplog.records if "managed-config refused" in r.getMessage()]
        assert refused and refused[0].levelno == logging.WARNING

    def test_nested_codex_write_logs_full_key(self, cdk_json: Path, caplog):
        with caplog.at_level(logging.INFO, logger=self.LOGGER):
            set_codex_reasoning_effort("high", config_path=cdk_json)
        line = next(r for r in caplog.records if "managed-config write" in r.getMessage())
        assert "key=bedrock.codex.reasoning_effort" in line.getMessage()


# =============================================================================
# Engine: scalar keys (region roles + Bedrock model/reasoning defaults)
# =============================================================================


class TestEngineScalars:
    def test_set_role_scalar_writes_and_reports(self, cdk_json: Path):
        report = set_deployment_region_role("monitoring", "us-west-2", config_path=cdk_json)
        assert report.changed is True
        assert report.action == "set"
        assert report.old == "us-east-2"
        assert report.new == "us-west-2"
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        assert written["context"]["deployment_regions"]["monitoring"] == "us-west-2"
        # Untouched siblings stay untouched.
        assert written["context"]["deployment_regions"]["global"] == "us-east-2"

    def test_set_role_scalar_is_idempotent(self, cdk_json: Path):
        before = cdk_json.read_bytes()
        report = set_deployment_region_role("global", "us-east-2", config_path=cdk_json)
        assert report.changed is False
        assert "already the value" in report.summary()
        assert cdk_json.read_bytes() == before

    def test_set_role_scalar_unknown_region_rejected(self, cdk_json: Path):
        with pytest.raises(ManagedConfigError, match="Invalid region 'xx-bogus-9'"):
            set_deployment_region_role("global", "xx-bogus-9", config_path=cdk_json)

    def test_set_role_scalar_cross_partition_rejected(self, cdk_json: Path):
        with pytest.raises(ManagedConfigError, match="single AWS partition"):
            set_deployment_region_role("api_gateway", "cn-north-1", config_path=cdk_json)

    def test_unknown_role_rejected(self, cdk_json: Path):
        with pytest.raises(ManagedConfigError, match="unknown deployment-region role"):
            set_deployment_region_role("bogus_role", "us-east-1", config_path=cdk_json)

    def test_scalar_wrong_type_refused(self, tmp_path: Path):
        path = tmp_path / "cdk.json"
        path.write_text(
            json.dumps({"context": {"deployment_regions": {"global": 42}}}),
            encoding="utf-8",
        )
        with pytest.raises(ManagedConfigError, match="must be a JSON string"):
            set_deployment_region_role("global", "us-east-1", config_path=path)

    def test_set_mission_model_preserves_siblings(self, cdk_json: Path):
        report = set_mission_default_model("us.amazon.nova-2-lite-v1:0", config_path=cdk_json)
        assert report.changed is True
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        bedrock = written["context"]["bedrock"]
        assert bedrock["mission_default_model_id"] == "us.amazon.nova-2-lite-v1:0"
        assert bedrock["generation_reasoning"] == {"effort": "high"}
        # Repointing Mission never repoints the advisor or autopilot.
        assert bedrock["capacity_advisor_default_model_id"] == "global.anthropic.claude-opus-5"
        assert bedrock["claude_code_default_model_id"] == "global.anthropic.claude-opus-5"

    def test_set_capacity_advisor_model_preserves_siblings(self, cdk_json: Path):
        report = set_capacity_advisor_default_model(
            "us.amazon.nova-2-lite-v1:0", config_path=cdk_json
        )
        assert report.changed is True
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        bedrock = written["context"]["bedrock"]
        assert bedrock["capacity_advisor_default_model_id"] == "us.amazon.nova-2-lite-v1:0"
        assert bedrock["generation_reasoning"] == {"effort": "high"}
        # Repointing the advisor never repoints Mission or autopilot.
        assert bedrock["mission_default_model_id"] == "global.anthropic.claude-opus-5"
        assert bedrock["claude_code_default_model_id"] == "global.anthropic.claude-opus-5"

    def test_set_claude_code_model_preserves_siblings(self, cdk_json: Path):
        report = set_claude_code_default_model(
            "us.anthropic.claude-sonnet-4-6", config_path=cdk_json
        )
        assert report.changed is True
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        bedrock = written["context"]["bedrock"]
        assert bedrock["claude_code_default_model_id"] == "us.anthropic.claude-sonnet-4-6"
        assert bedrock["generation_reasoning"] == {"effort": "high"}
        assert bedrock["codex_default_model_id"] == "global.openai.gpt-5.6-sol"
        assert bedrock["codex"] == {"reasoning_effort": "xhigh"}
        # Repointing Claude Code never repoints Mission, the advisor, or Codex.
        assert bedrock["mission_default_model_id"] == "global.anthropic.claude-opus-5"
        assert bedrock["capacity_advisor_default_model_id"] == "global.anthropic.claude-opus-5"

    def test_set_codex_model_preserves_reasoning_and_siblings(self, cdk_json: Path):
        report = set_codex_default_model("global.openai.gpt-5.7", config_path=cdk_json)
        assert report.changed is True
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        bedrock = written["context"]["bedrock"]
        assert bedrock["codex_default_model_id"] == "global.openai.gpt-5.7"
        assert bedrock["codex"] == {"reasoning_effort": "xhigh"}
        assert bedrock["generation_reasoning"] == {"effort": "high"}
        assert bedrock["mission_default_model_id"] == "global.anthropic.claude-opus-5"
        assert bedrock["capacity_advisor_default_model_id"] == "global.anthropic.claude-opus-5"
        assert bedrock["claude_code_default_model_id"] == "global.anthropic.claude-opus-5"

    def test_set_codex_reasoning_preserves_model_and_siblings(self, cdk_json: Path):
        report = set_codex_reasoning_effort("high", config_path=cdk_json)
        assert report.changed is True
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        bedrock = written["context"]["bedrock"]
        assert bedrock["codex"] == {"reasoning_effort": "high"}
        assert bedrock["codex_default_model_id"] == "global.openai.gpt-5.6-sol"
        assert bedrock["generation_reasoning"] == {"effort": "high"}
        assert bedrock["mission_default_model_id"] == "global.anthropic.claude-opus-5"
        assert bedrock["capacity_advisor_default_model_id"] == "global.anthropic.claude-opus-5"
        assert bedrock["claude_code_default_model_id"] == "global.anthropic.claude-opus-5"

    def test_set_codex_reasoning_is_idempotent(self, cdk_json: Path):
        before = cdk_json.read_bytes()
        report = set_codex_reasoning_effort("xhigh", config_path=cdk_json)
        assert report.changed is False
        assert report.key_id == "bedrock.codex.reasoning_effort"
        assert cdk_json.read_bytes() == before

    def test_set_opencode_model_preserves_every_sibling(self, cdk_json: Path):
        report = set_opencode_default_model("us.moonshotai.kimi-k3", config_path=cdk_json)

        assert report.changed is True
        assert report.key_id == "bedrock.opencode_default_model_id"
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        bedrock = written["context"]["bedrock"]
        assert bedrock["opencode_default_model_id"] == "us.moonshotai.kimi-k3"
        # Repointing OpenCode never repoints Mission, the advisor, Claude Code, or Codex.
        assert bedrock["codex_default_model_id"] == "global.openai.gpt-5.6-sol"
        assert bedrock["codex"] == {"reasoning_effort": "xhigh"}
        assert bedrock["generation_reasoning"] == {"effort": "high"}
        assert bedrock["mission_default_model_id"] == "global.anthropic.claude-opus-5"
        assert bedrock["capacity_advisor_default_model_id"] == "global.anthropic.claude-opus-5"
        assert bedrock["claude_code_default_model_id"] == "global.anthropic.claude-opus-5"

    def test_set_opencode_model_is_idempotent(self, cdk_json: Path):
        before = cdk_json.read_bytes()
        report = set_opencode_default_model("global.moonshotai.kimi-k3", config_path=cdk_json)
        assert report.changed is False
        assert cdk_json.read_bytes() == before

    def test_set_opencode_model_materializes_the_key_when_absent(self, cdk_json: Path):
        document = json.loads(cdk_json.read_text(encoding="utf-8"))
        del document["context"]["bedrock"]["opencode_default_model_id"]
        cdk_json.write_text(json.dumps(document), encoding="utf-8")

        report = set_opencode_default_model("global.moonshotai.kimi-k3", config_path=cdk_json)

        assert report.changed is True
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        assert written["context"]["bedrock"]["opencode_default_model_id"] == (
            "global.moonshotai.kimi-k3"
        )

    def test_set_mission_model_empty_rejected(self, cdk_json: Path):
        with pytest.raises(ManagedConfigError, match="non-empty string"):
            set_mission_default_model("   ", config_path=cdk_json)

    def test_set_mission_model_surrounding_whitespace_rejected(self, cdk_json: Path):
        with pytest.raises(ManagedConfigError, match="whitespace"):
            set_mission_default_model(" model-id ", config_path=cdk_json)

    def test_set_capacity_advisor_model_empty_rejected(self, cdk_json: Path):
        with pytest.raises(
            ManagedConfigError,
            match=re.escape("bedrock.capacity_advisor_default_model_id must be a non-empty string"),
        ):
            set_capacity_advisor_default_model("   ", config_path=cdk_json)

    def test_set_capacity_advisor_model_surrounding_whitespace_rejected(self, cdk_json: Path):
        with pytest.raises(
            ManagedConfigError,
            match=re.escape("bedrock.capacity_advisor_default_model_id must not have"),
        ):
            set_capacity_advisor_default_model(" model-id ", config_path=cdk_json)

    def test_set_claude_code_model_empty_rejected(self, cdk_json: Path):
        with pytest.raises(
            ManagedConfigError,
            match=re.escape("bedrock.claude_code_default_model_id must be a non-empty string"),
        ):
            set_claude_code_default_model("   ", config_path=cdk_json)

    def test_set_claude_code_model_surrounding_whitespace_rejected(self, cdk_json: Path):
        with pytest.raises(
            ManagedConfigError,
            match=re.escape("bedrock.claude_code_default_model_id must not have"),
        ):
            set_claude_code_default_model(" model-id ", config_path=cdk_json)

    def test_set_codex_model_empty_rejected(self, cdk_json: Path):
        with pytest.raises(
            ManagedConfigError,
            match=re.escape("bedrock.codex_default_model_id must be a non-empty string"),
        ):
            set_codex_default_model("   ", config_path=cdk_json)

    def test_absent_codex_model_empty_is_refused_not_noop(self, tmp_path: Path):
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps({"context": {"project_name": "gco"}}), encoding="utf-8")
        before = path.read_bytes()
        with pytest.raises(
            ManagedConfigError,
            match=re.escape("bedrock.codex_default_model_id must be a non-empty string"),
        ):
            set_codex_default_model("", config_path=path)
        assert path.read_bytes() == before

    def test_set_codex_model_surrounding_whitespace_rejected(self, cdk_json: Path):
        with pytest.raises(
            ManagedConfigError,
            match=re.escape("bedrock.codex_default_model_id must not have"),
        ):
            set_codex_default_model(" model-id ", config_path=cdk_json)

    @pytest.mark.parametrize("model_id", ["", "   "])
    def test_set_opencode_model_empty_rejected(self, cdk_json: Path, model_id: str):
        before = cdk_json.read_bytes()
        with pytest.raises(
            ManagedConfigError,
            match=re.escape("bedrock.opencode_default_model_id must be a non-empty string"),
        ):
            set_opencode_default_model(model_id, config_path=cdk_json)
        assert cdk_json.read_bytes() == before

    def test_set_opencode_model_surrounding_whitespace_rejected(self, cdk_json: Path):
        with pytest.raises(
            ManagedConfigError,
            match=re.escape("bedrock.opencode_default_model_id must not have"),
        ):
            set_opencode_default_model(" model-id ", config_path=cdk_json)

    @pytest.mark.parametrize("effort", ["minimal", "low", "medium", "high", "xhigh"])
    def test_set_codex_reasoning_accepts_supported_values(self, cdk_json: Path, effort: str):
        set_codex_reasoning_effort(effort, config_path=cdk_json)
        status = get_bedrock_model_status(config_path=cdk_json)
        assert status["codex_reasoning_effort"] == effort

    def test_set_codex_reasoning_rejects_unknown_effort(self, cdk_json: Path):
        with pytest.raises(ManagedConfigError, match="must be one of"):
            set_codex_reasoning_effort("extreme", config_path=cdk_json)

    def test_set_codex_reasoning_rejects_non_object_container(self, cdk_json: Path):
        document = json.loads(cdk_json.read_text(encoding="utf-8"))
        document["context"]["bedrock"]["codex"] = "xhigh"
        cdk_json.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(
            ManagedConfigError, match=re.escape("context.bedrock.codex must be a JSON object")
        ):
            set_codex_reasoning_effort("high", config_path=cdk_json)

    def test_unchanged_codex_reasoning_rejects_unknown_siblings(self, cdk_json: Path):
        document = json.loads(cdk_json.read_text(encoding="utf-8"))
        document["context"]["bedrock"]["codex"]["summary"] = "detailed"
        cdk_json.write_text(json.dumps(document), encoding="utf-8")
        before = cdk_json.read_bytes()
        with pytest.raises(ManagedConfigError, match="unexpected keys: summary"):
            set_codex_reasoning_effort("xhigh", config_path=cdk_json)
        assert cdk_json.read_bytes() == before

    def test_bedrock_status_reads_every_configured_value(self, cdk_json: Path):
        status = get_bedrock_model_status(config_path=cdk_json)
        assert status["mission_default_model_id"] == "global.anthropic.claude-opus-5"
        assert status["capacity_advisor_default_model_id"] == "global.anthropic.claude-opus-5"
        assert status["claude_code_default_model_id"] == "global.anthropic.claude-opus-5"
        assert status["codex_default_model_id"] == "global.openai.gpt-5.6-sol"
        assert status["codex_reasoning_effort"] == "xhigh"
        assert status["opencode_default_model_id"] == "global.moonshotai.kimi-k3"
        assert status["config_path"] == str(cdk_json)

    def test_bedrock_container_materialized_when_absent(self, tmp_path: Path):
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps({"context": {"project_name": "gco"}}), encoding="utf-8")
        report = set_mission_default_model("global.anthropic.claude-opus-5", config_path=path)
        assert report.changed is True
        assert report.old == ""  # the reader-level "unset" default
        written = json.loads(path.read_text(encoding="utf-8"))
        assert written["context"]["bedrock"] == {
            "mission_default_model_id": "global.anthropic.claude-opus-5"
        }

    def test_claude_code_leaf_materialized_when_absent(self, tmp_path: Path):
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps({"context": {"project_name": "gco"}}), encoding="utf-8")
        report = set_claude_code_default_model("global.anthropic.claude-opus-5", config_path=path)
        assert report.changed is True
        assert report.old == ""  # the reader-level "unset" default
        written = json.loads(path.read_text(encoding="utf-8"))
        assert written["context"]["bedrock"] == {
            "claude_code_default_model_id": "global.anthropic.claude-opus-5"
        }

    def test_codex_nested_path_materialized_when_absent(self, tmp_path: Path):
        path = tmp_path / "cdk.json"
        path.write_text(json.dumps({"context": {"project_name": "gco"}}), encoding="utf-8")
        report = set_codex_reasoning_effort("high", config_path=path)
        assert report.changed is True
        assert report.old == ""
        written = json.loads(path.read_text(encoding="utf-8"))
        assert written["context"]["bedrock"] == {"codex": {"reasoning_effort": "high"}}


# =============================================================================
# CLI veneers: gco stacks regions list/add/remove
# =============================================================================


class TestRegionsCli:
    def test_list_json_round_trips_the_status(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["--output", "json", "stacks", "regions", "list", "--config-path", str(cdk_json)],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["regional"] == ["us-east-1"]  # real list on the MCP path
        assert payload["partition"] == "aws"

    def test_list_table_joins_regional_for_humans(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(cli, ["stacks", "regions", "list", "--config-path", str(cdk_json)])
        assert result.exit_code == 0, result.output
        assert "us-east-1" in result.output
        assert "[1 items]" not in result.output

    def test_add_with_yes_writes_and_hints_deploy(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["stacks", "regions", "add", "us-west-2", "--config-path", str(cdk_json), "-y"],
        )
        assert result.exit_code == 0, result.output
        assert "add 'us-west-2'" in result.output
        assert "no stacks were deployed" in result.output.lower()
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        assert written["context"]["deployment_regions"]["regional"] == [
            "us-east-1",
            "us-west-2",
        ]

    def test_add_declined_confirmation_aborts_without_write(self, cdk_json: Path):
        before = cdk_json.read_bytes()
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["stacks", "regions", "add", "us-west-2", "--config-path", str(cdk_json)],
            input="n\n",
        )
        assert result.exit_code != 0
        assert cdk_json.read_bytes() == before

    def test_add_invalid_region_exits_nonzero(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["stacks", "regions", "add", "xx-bogus-9", "--config-path", str(cdk_json), "-y"],
        )
        assert result.exit_code == 1
        assert "refusing to update" in result.output

    def test_remove_warns_stack_not_destroyed(self, cdk_json: Path):
        runner = CliRunner()
        runner.invoke(
            cli,
            ["stacks", "regions", "add", "us-west-2", "--config-path", str(cdk_json), "-y"],
        )
        result = runner.invoke(
            cli,
            [
                "stacks",
                "regions",
                "remove",
                "us-west-2",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "remove 'us-west-2'" in result.output
        assert "destroy" in result.output.lower()

    def test_remove_absent_region_is_noop_success(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "regions",
                "remove",
                "eu-west-1",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "no change" in result.output

    def test_set_role_with_yes_writes_and_hints(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "regions",
                "set",
                "monitoring",
                "us-west-2",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "set 'us-west-2'" in result.output
        assert "deploy-all" in result.output
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        assert written["context"]["deployment_regions"]["monitoring"] == "us-west-2"

    def test_set_rejects_bad_role_at_parse_time(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["stacks", "regions", "set", "bogus", "us-east-1", "--config-path", str(cdk_json)],
        )
        assert result.exit_code == 2  # click.Choice rejects before our code runs

    def test_set_declined_confirmation_aborts_without_write(self, cdk_json: Path):
        before = cdk_json.read_bytes()
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "regions",
                "set",
                "global",
                "us-west-2",
                "--config-path",
                str(cdk_json),
            ],
            input="n\n",
        )
        assert result.exit_code != 0
        assert cdk_json.read_bytes() == before


class TestBedrockCli:
    def test_show_reports_every_model_and_path(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["--output", "json", "stacks", "bedrock", "show", "--config-path", str(cdk_json)],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["mission_default_model_id"] == "global.anthropic.claude-opus-5"
        assert payload["capacity_advisor_default_model_id"] == "global.anthropic.claude-opus-5"
        assert payload["claude_code_default_model_id"] == "global.anthropic.claude-opus-5"
        assert payload["codex_default_model_id"] == "global.openai.gpt-5.6-sol"
        assert payload["codex_reasoning_effort"] == "xhigh"
        assert payload["opencode_default_model_id"] == "global.moonshotai.kimi-k3"

    def test_set_claude_code_model_with_yes_writes(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-claude-code-model",
                "us.anthropic.claude-sonnet-4-6",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "set 'us.anthropic.claude-sonnet-4-6'" in result.output
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        bedrock = written["context"]["bedrock"]
        assert bedrock["claude_code_default_model_id"] == "us.anthropic.claude-sonnet-4-6"
        assert bedrock["mission_default_model_id"] == "global.anthropic.claude-opus-5"
        assert bedrock["capacity_advisor_default_model_id"] == "global.anthropic.claude-opus-5"

    def test_set_claude_code_model_empty_exits_nonzero(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-claude-code-model",
                "  ",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 1
        assert "refusing to update" in result.output

    def test_set_mission_model_with_yes_writes(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-mission-model",
                "us.amazon.nova-2-lite-v1:0",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "set 'us.amazon.nova-2-lite-v1:0'" in result.output
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        assert (
            written["context"]["bedrock"]["mission_default_model_id"]
            == "us.amazon.nova-2-lite-v1:0"
        )

    def test_set_mission_model_empty_exits_nonzero(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["stacks", "bedrock", "set-mission-model", "  ", "--config-path", str(cdk_json), "-y"],
        )
        assert result.exit_code == 1
        assert "refusing to update" in result.output

    def test_set_capacity_advisor_model_with_yes_writes(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-capacity-advisor-model",
                "us.amazon.nova-2-lite-v1:0",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "set 'us.amazon.nova-2-lite-v1:0'" in result.output
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        assert (
            written["context"]["bedrock"]["capacity_advisor_default_model_id"]
            == "us.amazon.nova-2-lite-v1:0"
        )

    def test_set_capacity_advisor_model_empty_exits_nonzero(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-capacity-advisor-model",
                "  ",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 1
        assert "refusing to update" in result.output

    def test_set_codex_model_with_yes_writes(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-codex-model",
                "global.openai.gpt-5.7",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 0, result.output
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        bedrock = written["context"]["bedrock"]
        assert bedrock["codex_default_model_id"] == "global.openai.gpt-5.7"
        assert bedrock["codex"] == {"reasoning_effort": "xhigh"}

    def test_set_codex_model_empty_exits_nonzero(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-codex-model",
                "  ",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 1
        assert "refusing to update" in result.output

    def test_set_codex_reasoning_effort_with_yes_writes(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-codex-reasoning-effort",
                "high",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 0, result.output
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        bedrock = written["context"]["bedrock"]
        assert bedrock["codex"] == {"reasoning_effort": "high"}
        assert bedrock["codex_default_model_id"] == "global.openai.gpt-5.6-sol"

    def test_set_opencode_model_with_yes_writes(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-opencode-model",
                "us.moonshotai.kimi-k3",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 0, result.output
        written = json.loads(cdk_json.read_text(encoding="utf-8"))
        bedrock = written["context"]["bedrock"]
        assert bedrock["opencode_default_model_id"] == "us.moonshotai.kimi-k3"
        assert bedrock["codex_default_model_id"] == "global.openai.gpt-5.6-sol"
        assert bedrock["claude_code_default_model_id"] == "global.anthropic.claude-opus-5"

    def test_set_opencode_model_prompts_and_declining_leaves_the_file_alone(self, cdk_json: Path):
        before = cdk_json.read_bytes()
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-opencode-model",
                "us.moonshotai.kimi-k3",
                "--config-path",
                str(cdk_json),
            ],
            input="n\n",
        )
        assert result.exit_code != 0
        assert "Set bedrock.opencode_default_model_id to us.moonshotai.kimi-k3" in result.output
        assert cdk_json.read_bytes() == before

    def test_set_opencode_model_empty_exits_nonzero(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-opencode-model",
                "  ",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 1
        assert "refusing to update" in result.output

    def test_set_codex_reasoning_effort_rejects_unknown_choice(self, cdk_json: Path):
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "stacks",
                "bedrock",
                "set-codex-reasoning-effort",
                "extreme",
                "--config-path",
                str(cdk_json),
                "-y",
            ],
        )
        assert result.exit_code == 2
        assert "Invalid value for" in result.output
        assert "'extreme'" in result.output


# =============================================================================
# MCP tools: gating + argv translation
# =============================================================================


def _strip_region_tools() -> None:
    """Remove the gated region tools from the module-level mcp singleton."""
    for name in REGION_TOOLS:
        with contextlib.suppress(Exception):
            run_mcp.mcp.local_provider.remove_tool(name)


def _list_tool_names() -> set[str]:
    tools = asyncio.run(run_mcp.mcp._list_tools())
    return {t.name for t in tools}


class TestMcpRegionToolsGating:
    @pytest.fixture(autouse=True)
    def _clean(self):
        _strip_region_tools()
        importlib.reload(run_mcp)
        _strip_region_tools()

    def test_absent_by_default(self):
        names = _list_tool_names()
        for tool in REGION_TOOLS:
            assert tool not in names, f"{tool} leaked past the flag gate"

    def test_register_under_config_management_flag(self):
        with patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"}):
            importlib.reload(run_mcp)
            names = _list_tool_names()
        for tool in REGION_TOOLS:
            assert tool in names, f"{tool} missing under GCO_ENABLE_CONFIG_MANAGEMENT"
            assert hasattr(run_mcp, tool)


class TestMcpRegionToolsArgv:
    """The gated tools shell to the documented `gco stacks regions` argv."""

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_list_argv(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_deployment_regions()
            cmd = mock.call_args[0][0]
        assert cmd[-3:] == ["stacks", "regions", "list"]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_add_argv(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.add_deployment_region(region="us-west-2")
            cmd = mock.call_args[0][0]
        assert cmd[-5:] == ["stacks", "regions", "add", "us-west-2", "-y"]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_remove_argv(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.remove_deployment_region(region="us-west-2")
            cmd = mock.call_args[0][0]
        assert cmd[-5:] == ["stacks", "regions", "remove", "us-west-2", "-y"]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_set_role_argv(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.set_deployment_region(role="monitoring", region="us-west-2")
            cmd = mock.call_args[0][0]
        assert cmd[-6:] == ["stacks", "regions", "set", "monitoring", "us-west-2", "-y"]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_set_eks_endpoint_access_argv_with_cidrs(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.set_eks_endpoint_access(mode="PUBLIC_AND_PRIVATE", cidrs=["203.0.113.7/32"])
            cmd = mock.call_args[0][0]
        assert cmd[-8:] == [
            "stacks",
            "eks",
            "endpoint",
            "set",
            "PUBLIC_AND_PRIVATE",
            "--cidr",
            "203.0.113.7/32",
            "-y",
        ]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_set_eks_endpoint_access_argv_private(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.set_eks_endpoint_access(mode="PRIVATE")
            cmd = mock.call_args[0][0]
        assert cmd[-6:] == ["stacks", "eks", "endpoint", "set", "PRIVATE", "-y"]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_set_mission_model_argv(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.set_mission_default_model(model_id="global.anthropic.claude-opus-5")
            cmd = mock.call_args[0][0]
        assert cmd[-5:] == [
            "stacks",
            "bedrock",
            "set-mission-model",
            "global.anthropic.claude-opus-5",
            "-y",
        ]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_set_capacity_advisor_model_argv(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.set_capacity_advisor_default_model(model_id="global.anthropic.claude-opus-5")
            cmd = mock.call_args[0][0]
        assert cmd[-5:] == [
            "stacks",
            "bedrock",
            "set-capacity-advisor-model",
            "global.anthropic.claude-opus-5",
            "-y",
        ]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_set_claude_code_model_argv(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.set_claude_code_default_model(model_id="global.anthropic.claude-opus-5")
            cmd = mock.call_args[0][0]
        assert cmd[-5:] == [
            "stacks",
            "bedrock",
            "set-claude-code-model",
            "global.anthropic.claude-opus-5",
            "-y",
        ]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_set_codex_model_argv(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.set_codex_default_model(model_id="global.openai.gpt-5.6-sol")
            cmd = mock.call_args[0][0]
        assert cmd[-5:] == [
            "stacks",
            "bedrock",
            "set-codex-model",
            "global.openai.gpt-5.6-sol",
            "-y",
        ]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_set_opencode_model_argv(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.set_opencode_default_model(model_id="global.moonshotai.kimi-k3")
            cmd = mock.call_args[0][0]
        assert cmd[-5:] == [
            "stacks",
            "bedrock",
            "set-opencode-model",
            "global.moonshotai.kimi-k3",
            "-y",
        ]

    @patch.dict(os.environ, {"GCO_ENABLE_CONFIG_MANAGEMENT": "true"})
    def test_set_codex_reasoning_effort_argv(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.set_codex_reasoning_effort(reasoning_effort="xhigh")
            cmd = mock.call_args[0][0]
        assert cmd[-5:] == [
            "stacks",
            "bedrock",
            "set-codex-reasoning-effort",
            "xhigh",
            "-y",
        ]


# =============================================================================
# Registry contract
# =============================================================================


class TestRegistryContract:
    def test_registry_entry_shape(self):
        key = REGIONAL_DEPLOYMENT_REGIONS
        assert key.key_id == "deployment_regions.regional"
        assert key.container == "deployment_regions"
        assert key.leaf == "regional"
        assert key.default == ("us-east-1",)

    def test_scalar_registry_covers_the_three_roles(self):
        assert sorted(DEPLOYMENT_REGION_SCALARS) == ["api_gateway", "global", "monitoring"]
        for role, key in DEPLOYMENT_REGION_SCALARS.items():
            assert key.key_id == f"deployment_regions.{role}"
            assert key.container == "deployment_regions"
            assert key.leaf == role
            assert key.default == "us-east-2"  # matches the reader contract

    def test_mission_registry_entry_shape(self):
        key = MISSION_DEFAULT_MODEL
        assert key.key_id == "bedrock.mission_default_model_id"
        assert key.container == "bedrock"
        assert key.leaf == "mission_default_model_id"

    def test_capacity_advisor_registry_entry_shape(self):
        key = CAPACITY_ADVISOR_DEFAULT_MODEL
        assert key.key_id == "bedrock.capacity_advisor_default_model_id"
        assert key.container == "bedrock"
        assert key.leaf == "capacity_advisor_default_model_id"

    def test_claude_code_registry_entry_shape(self):
        key = CLAUDE_CODE_DEFAULT_MODEL
        assert key.key_id == "bedrock.claude_code_default_model_id"
        assert key.container == "bedrock"
        assert key.leaf == "claude_code_default_model_id"
        assert key.nested == ()

    def test_codex_model_registry_entry_shape(self):
        key = CODEX_DEFAULT_MODEL
        assert key.key_id == "bedrock.codex_default_model_id"
        assert key.container == "bedrock"
        assert key.leaf == "codex_default_model_id"
        assert key.nested == ()

    def test_codex_reasoning_registry_entry_shape(self):
        key = CODEX_REASONING_EFFORT
        assert key.key_id == "bedrock.codex.reasoning_effort"
        assert key.container == "bedrock"
        assert key.leaf == "reasoning_effort"
        assert key.nested == ("codex",)

    def test_opencode_model_registry_entry_shape(self):
        key = OPENCODE_DEFAULT_MODEL
        assert key.key_id == "bedrock.opencode_default_model_id"
        assert key.container == "bedrock"
        assert key.leaf == "opencode_default_model_id"
        assert key.nested == ()
