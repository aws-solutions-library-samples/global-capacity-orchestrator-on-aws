"""
Tests for the GCO MCP server (gco_mcp/run_mcp.py). Core unit tests — `_run_cli`
wrapper, tool registration, per-tool argv translation (every public tool),
resource registration counts, resource content reading. The single largest MCP
test file.

Drives the thin _run_cli wrapper that subprocesses the `gco` CLI with
--output json, covering success, empty-stdout → {"status":"ok"}, non-zero
exits mapped to {"error":..., "exit_code":...}, the stderr/stdout
fallback, TimeoutExpired surfacing, FileNotFoundError when gco isn't on
PATH, and cwd pinning to PROJECT_ROOT. Also asserts tool registration —
base tool count, gated reserve_capacity registration when
GCO_ENABLE_CAPACITY_PURCHASE=true, and expected tool name set —
without mocking the FastMCP server itself.
"""

import asyncio
import importlib
import inspect
import json
import logging
import os
import typing
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import gco_mcp.run_mcp as run_mcp
from gco_mcp import cli_runner


class TestRunCli:
    """Tests for the _run_cli helper function."""

    def test_successful_command(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout='{"jobs": []}', stderr="")
            result = cli_runner._run_cli("jobs", "list")
            assert result == '{"jobs": []}'
            mock_run.assert_called_once()
            cmd = mock_run.call_args[0][0]
            assert os.path.basename(cmd[0]) == "gco"
            assert "--output" in cmd
            assert "json" in cmd

    def test_empty_stdout_fails_closed(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            result = cli_runner._run_cli("stacks", "list")
            payload = json.loads(result)
            assert payload["exit_code"] == 1
            assert "empty stdout" in payload["error"]

    @pytest.mark.parametrize(
        "stdout",
        ["not json", '{}\n{"second": true}', "NaN", "Infinity", "-Infinity"],
    )
    def test_malformed_or_multiple_success_stdout_fails_closed(self, stdout):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=stdout, stderr="warning")
            result = cli_runner._run_cli("jobs", "delete", "old-job")

        payload = json.loads(result)
        assert payload["exit_code"] == 1
        assert "malformed or multiple" in payload["error"]

    def test_nonzero_exit_returns_error(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="Stack not found")
            result = cli_runner._run_cli("stacks", "status", "bad-stack")
            parsed = json.loads(result)
            assert parsed["error"] == "Stack not found"
            assert parsed["exit_code"] == 1

    def test_nonzero_exit_falls_back_to_stdout(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="some output", stderr="")
            result = cli_runner._run_cli("jobs", "get", "missing")
            parsed = json.loads(result)
            assert parsed["error"] == "some output"

    def test_timeout_returns_error(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock_run:
            import subprocess

            mock_run.side_effect = subprocess.TimeoutExpired(
                cmd="gco", timeout=120
            )  # nosemgrep: dangerous-subprocess-use-audit - test fixture: mocking TimeoutExpired with static string, not a real subprocess call
            result = cli_runner._run_cli("stacks", "deploy-all")
            parsed = json.loads(result)
            assert "timed out" in parsed["error"].lower()

    def test_cli_not_found_returns_error(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock_run:
            mock_run.side_effect = FileNotFoundError()
            result = cli_runner._run_cli("jobs", "list")
            parsed = json.loads(result)
            assert "not found" in parsed["error"].lower()

    def test_passes_cwd_as_project_root(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
            cli_runner._run_cli("stacks", "list")
            assert mock_run.call_args[1]["cwd"] == str(cli_runner.PROJECT_ROOT)


class TestServerMetadata:
    """Guard that server-level metadata stays in sync with the project."""

    def test_mcp_server_version_matches_project_version(self):
        """The MCP server must report the same version string as the project.

        ``_MCP_SERVER_VERSION`` feeds the startup audit log and any future
        ``server_info`` surface; hard-coding it would silently drift from the
        canonical ``VERSION`` file that the rest of the tree tracks via
        ``scripts/bump_version.py``. Keeping the assertion tight here makes
        the drift loud at test time.
        """
        # Import from the gco package the same way the MCP server does,
        # so this test fails if the import chain ever breaks (e.g. someone
        # deletes gco/_version.py and leaves MCP hard-coding a literal).
        from gco._version import __version__ as project_version

        assert project_version == run_mcp._PROJECT_VERSION
        assert project_version == run_mcp._MCP_SERVER_VERSION

    def test_mcp_server_version_matches_version_file(self):
        """End-to-end: ``VERSION`` → ``gco/_version`` → ``run_mcp`` should agree.

        This catches the case where ``gco/_version.py`` hasn't been re-synced
        from ``VERSION`` (e.g. ``bump_version.py`` only wrote to ``VERSION``
        and the Python mirror was forgotten).
        """
        version_file = cli_runner.PROJECT_ROOT / "VERSION"
        if not version_file.is_file():
            import pytest

            pytest.skip("VERSION file missing from repo root")
        expected = version_file.read_text().strip()
        assert expected == run_mcp._MCP_SERVER_VERSION, (
            f"MCP server reports {run_mcp._MCP_SERVER_VERSION!r} but VERSION "
            f"file contains {expected!r} — run scripts/bump_version.py to resync."
        )


class TestImportSafety:
    """Importing the package is singleton-safe and inert."""

    def test_package_imports_share_one_server(self):
        package_entrypoint = importlib.import_module("gco_mcp.run_mcp")
        package_server = importlib.import_module("gco_mcp.server")

        assert package_entrypoint is run_mcp
        assert package_server.mcp is run_mcp.mcp

    def test_reload_does_not_emit_startup_log_or_assume_role(self):
        import gco_mcp.audit as audit_module
        import gco_mcp.iam as iam_module

        try:
            with (
                patch.object(audit_module, "emit_startup_log") as emit,
                patch.object(iam_module, "assume_mcp_role") as assume,
            ):
                importlib.reload(run_mcp)
                emit.assert_not_called()
                assume.assert_not_called()
        finally:
            # Restore the real imported function references without invoking
            # runtime initialization; reload itself must remain side-effect free.
            importlib.reload(run_mcp)


class TestToolRegistration:
    """Verify tools are registered with correct signatures.

    Uses ``mcp._list_tools()`` to bypass the BM25/Code-Mode catalog-replacement
    transforms wired in ``gco_mcp/server.py``. The public ``list_tools()`` is what
    clients see — the BM25 transform replaces it with a synthetic
    ``search_tools``/``call_tool`` pair plus the always-visible entry-points,
    so testing registration against it would only ever see ~5 tools regardless
    of what's registered. The underlying registry is what we actually want to
    assert against here.
    """

    def test_tool_count(self):
        tools = asyncio.run(run_mcp.mcp._list_tools())
        # base_count is the default registry: the read-only and low-risk tools.
        # Each optional family below adds its tools when its flag (or
        # GCO_ENABLE_ALL_TOOLS) is on. The counts the docs quote are rewritten
        # by `python scripts/generate_doc_indexes.py --write mcp-counts` and
        # checked by tests/test_mcp_tool_count_docs.py.
        base_count = 159
        tool_names = [t.name for t in tools]
        expected = base_count
        if "reserve_capacity" in tool_names:
            # reserve_capacity + create_reservation register together under
            # GCO_ENABLE_CAPACITY_PURCHASE.
            expected += 2
        if "images_build" in tool_names:
            expected += 2  # images_build + images_push register together
        if "images_mirror" in tool_names:
            expected += 1  # images_mirror (also GCO_ENABLE_IMAGE_PUBLISH-gated)
        if "delete_job" in tool_names:
            # The destructive-gated non-image tools register together with the
            # four destructive image variants, including local task-history
            # prune and the Slurm scancel.
            expected += 16
        if "models_upload" in tool_names:
            # central + regional + KV-cache upload tools share the model-upload gate
            expected += 3
        if "deploy_stack" in tool_names:
            # deploy_stack + deploy_all + bootstrap_cdk + addons_install
            expected += 4
        if "destroy_stack" in tool_names:
            expected += 2  # destroy_stack + destroy_all
        if "metrics_from_local_file" in tool_names:
            expected += 1  # gated by GCO_ENABLE_LOCAL_METRICS
        if "metrics_semantic_progress" in tool_names:
            expected += 1  # gated by GCO_ENABLE_SEMANTIC_PROGRESS
        if "sync_storage_bucket" in tool_names:
            expected += 1  # gated by GCO_ENABLE_LOCAL_STORAGE_SYNC
        if "add_deployment_region" in tool_names:
            # list/add/remove/set_deployment_region, the EKS endpoint-access
            # setter, plus the six managed Bedrock model/reasoning setters
            # register together under GCO_ENABLE_CONFIG_MANAGEMENT.
            expected += 11
        if "swarm_start" in tool_names:
            # The six swarm_* tools register together under GCO_ENABLE_SWARM.
            expected += 6
        if "runai_capacity" in tool_names:
            expected += 1  # gated by GCO_ENABLE_RUNAI_CAPACITY
        if "capacity_supportability" in tool_names:
            expected += 1  # gated by GCO_ENABLE_SUPPORTABILITY
        if "request_quota_increase" in tool_names:
            expected += 1  # gated by GCO_ENABLE_QUOTA_REQUESTS
        if "mission_start" in tool_names:
            # The ten mission_* tools register together under GCO_ENABLE_MISSION.
            expected += 10
        assert len(tools) == expected

    def test_all_tool_names(self):
        tools = asyncio.run(run_mcp.mcp._list_tools())
        names = {t.name for t in tools}
        expected = {
            # ── Job management ──
            # Read-only
            "list_jobs",
            "get_job",
            "get_job_logs",
            "get_job_events",
            "get_job_pods",
            "get_pod_logs",
            "get_job_metrics",
            "check_job_policy",
            "cluster_health",
            "queue_status",
            "get_job_validation_policy",
            # Mutating
            "submit_job_sqs",
            "submit_job_api",
            "retry_job",
            # ── Capacity (all read-only) ──
            "check_capacity",
            "instance_info",
            "recommend_capacity",
            "capacity_status",
            "recommend_region",
            "stay_or_move",
            "spot_prices",
            "ai_recommend",
            "list_reservations",
            "reservation_check",
            "find_capacity_blocks",
            "find_capacity_reservations",
            "find_training_plans",
            "list_training_plans",
            "capacity_history_show",
            "capacity_history_stats",
            "capacity_history_patterns",
            "capacity_predict",
            # ── Service quotas (read-only) ──
            "quotas_list",
            "quotas_search",
            "quotas_history",
            # ── Inference endpoints ──
            # Read-only
            "list_inference_endpoints",
            "inference_status",
            "inference_health",
            "list_endpoint_models",
            "invoke_inference",
            "chat_inference",
            # Mutating
            "deploy_inference",
            "scale_inference",
            "update_inference_image",
            "stop_inference",
            "start_inference",
            "add_inference_region",
            "remove_inference_region",
            "canary_deploy",
            "promote_canary",
            "rollback_canary",
            # Disaggregated (Mooncake) inference — low-risk
            "deploy_disaggregated_inference",
            "set_mooncake_topology",
            "configure_mooncake_store",
            "mooncake_topology_status",
            # ── Cost tracking ──
            # Read-only
            "cost_summary",
            "cost_by_region",
            "cost_trend",
            "cost_forecast",
            "cost_workloads",
            "cost_allocation_status",
            "cost_k8s_namespaces",
            "cost_k8s_regions",
            "cost_k8s_trend",
            "cost_k8s_top",
            "cost_report_status",
            "cost_report_list",
            # Mutating (low-risk: reversible billing toggle / S3 report write)
            "cost_allocation_activate",
            "cost_report_generate",
            # ── Infrastructure / stacks ──
            # Read-only
            "list_stacks",
            "stack_status",
            "fsx_status",
            "addons_status",
            "hyperpod_status",
            "hyperpod_preflight",
            # Mutating
            "setup_cluster_access",
            # ── Fleet status (read-only) ──
            "fleet_status",
            # ── Storage (all read-only) ──
            "list_storage_contents",
            "list_file_systems",
            "list_storage_buckets",
            "s3_inventory",
            # ── Model weights (all read-only) ──
            "list_models",
            "get_model_uri",
            # ── Metrics (read-only, default-on) ──
            "metrics_cloudwatch_get",
            "metrics_from_job_logs",
            "metrics_from_shared_storage_file",
            #
            # Async tools (all read-only, "safe" risk tier)
            #
            # Stacks inspection
            "stack_diff",
            "stack_outputs",
            "stack_synth",
            "valkey_status",
            "aurora_status",
            # EKS Capabilities (AWS-managed ACK / kro) and the self-managed
            # platform add-ons (Argo CD, Crossplane)
            "eks_capabilities_status",
            "gitops_status",
            "crossplane_status",
            # Slurm (the Slinky and AWS PCS clusters through /api/v1/slurm/*)
            "slurm_backends",
            "slurm_status",
            "slurm_partitions",
            "slurm_nodes",
            "slurm_queue",
            "slurm_job",
            "slurm_accounting",
            "slurm_submit",
            # Stacks mutating (cdk.json toggles)
            "enable_fsx",
            "disable_fsx",
            "enable_valkey",
            "disable_valkey",
            "enable_aurora",
            "disable_aurora",
            # Queue
            "queue_list",
            "queue_get",
            "queue_stats",
            # Mutating
            "queue_submit",
            # Templates
            "templates_list",
            "templates_get",
            # Mutating
            "templates_create",
            "templates_run",
            # Webhooks
            "webhooks_list",
            "webhooks_get",
            # Mutating
            "webhooks_create",
            # DAG
            "dag_validate",
            # Mutating
            "dag_run",
            # Dependency maintenance
            "deps_scan",
            # NodePools
            "nodepools_list",
            "nodepools_describe",
            # Mutating
            "nodepools_create_odcr",
            "nodepools_create_capacity_block",
            # Analytics
            "analytics_doctor",
            "analytics_status",
            "analytics_login_url",
            "analytics_users_list",
            # Mutating
            "enable_analytics",
            "disable_analytics",
            "analytics_user_add",
            # Cluster observability (monitoring)
            # Read-only
            "monitoring_status",
            "monitoring_users_list",
            # Mutating
            "enable_monitoring",
            "disable_monitoring",
            "monitoring_user_add",
            # Cluster connectivity (SSM tunnel) — read-only
            "cluster_tunnel_command",
            # Config
            "config_get",
            # Examples discovery
            "find_examples",
            # Docs discovery
            "find_docs",
            # Storage (read-only)
            "files_get",
            "files_access_points",
            # Storage (regional upload is added conditionally below)
            # ── Image registry ──
            # Read-only ("safe" risk tier)
            "images_list",
            "images_tags",
            "images_describe",
            "images_uri",
            "images_replication_get",
            "images_replication_status",
            "images_orphans",
            # Image mirror (read-only "safe")
            "images_mirror_plan",
            "images_mirror_status",
            # Administrative ("low-risk")
            "images_init",
            "images_lifecycle_get",
            "images_lifecycle_set",
            "images_replication_sync",
            # ── Long-running task observability (read-only) ──
            "task_status",
            "task_tail",
        }
        # reserve_capacity + create_reservation are conditionally registered via
        # env var and may also appear if a prior test reloaded the module
        if "reserve_capacity" in names:
            expected.add("reserve_capacity")
            expected.add("create_reservation")
        # Image-publish-gated tools register under GCO_ENABLE_IMAGE_PUBLISH.
        if "images_build" in names:
            expected.add("images_build")
            expected.add("images_push")
        # images_mirror is also GCO_ENABLE_IMAGE_PUBLISH-gated but registers
        # independently of the Progress-injected build/push pair.
        if "images_mirror" in names:
            expected.add("images_mirror")
        # Destructive-gated image tools register under
        # GCO_ENABLE_DESTRUCTIVE_OPERATIONS.
        if "images_delete_tag" in names:
            expected.update(
                {
                    "images_cleanup",
                    "images_prune",
                    "images_delete_tag",
                    "images_delete_repo",
                }
            )
        # Destructive-gated non-image tools also register under
        # GCO_ENABLE_DESTRUCTIVE_OPERATIONS — delete_job and delete_inference
        # moved here in the destructive-flag migration, joined by the new
        # delete_template/delete_webhook/delete_model/delete_nodepool/
        # analytics_user_remove/cancel_queue_job tools.
        if "delete_job" in names:
            expected.update(
                {
                    "delete_job",
                    "delete_inference",
                    "delete_template",
                    "delete_webhook",
                    "delete_model",
                    "delete_nodepool",
                    "analytics_user_remove",
                    "monitoring_user_remove",
                    "cancel_queue_job",
                    "cancel_reservation",
                    "task_prune",
                    "slurm_cancel",
                }
            )
        # Model-upload gated tools register together under GCO_ENABLE_MODEL_UPLOAD.
        if "models_upload" in names:
            expected.add("models_upload")
            expected.add("upload_to_regional_bucket")
            expected.add("populate_kv_cache")
        # Infrastructure-deploy gated tools register under
        # GCO_ENABLE_INFRASTRUCTURE_DEPLOY.
        if "deploy_stack" in names:
            expected.update(
                {
                    "deploy_stack",
                    "deploy_all",
                    "bootstrap_cdk",
                    "addons_install",
                }
            )
        # Infrastructure-destroy gated tools register under
        # GCO_ENABLE_INFRASTRUCTURE_DESTROY.
        if "destroy_stack" in names:
            expected.update({"destroy_stack", "destroy_all"})
        # Local-file metric reader registers under GCO_ENABLE_LOCAL_METRICS.
        if "metrics_from_local_file" in names:
            expected.add("metrics_from_local_file")
        # Semantic-progress judge registers under GCO_ENABLE_SEMANTIC_PROGRESS.
        if "metrics_semantic_progress" in names:
            expected.add("metrics_semantic_progress")
        # Local S3 transfer registers under GCO_ENABLE_LOCAL_STORAGE_SYNC.
        if "sync_storage_bucket" in names:
            expected.add("sync_storage_bucket")
        # The managed deployment-config veneers register together under
        # GCO_ENABLE_CONFIG_MANAGEMENT.
        if "add_deployment_region" in names:
            expected.update(
                {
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
                }
            )
        # Read-only Run:ai capacity registers under GCO_ENABLE_RUNAI_CAPACITY.
        if "runai_capacity" in names:
            expected.add("runai_capacity")
        # Capacity Manager supportability registers under GCO_ENABLE_SUPPORTABILITY.
        if "capacity_supportability" in names:
            expected.add("capacity_supportability")
        # Quota increase requests register under GCO_ENABLE_QUOTA_REQUESTS.
        if "request_quota_increase" in names:
            expected.add("request_quota_increase")
        # The six swarm_* tools register together under GCO_ENABLE_SWARM.
        if "swarm_start" in names:
            expected.update(
                {
                    "swarm_start",
                    "swarm_iterate",
                    "swarm_status",
                    "swarm_abort",
                    "swarm_list",
                    "swarm_plan",
                }
            )
        # The ten mission_* tools register together under GCO_ENABLE_MISSION.
        if "mission_start" in names:
            expected.update(
                {
                    "mission_start",
                    "mission_status",
                    "mission_iterate",
                    "mission_checkpoint",
                    "mission_complete",
                    "mission_abort",
                    "mission_resume",
                    "mission_history",
                    "mission_list",
                    "mission_memory_search",
                }
            )
        assert names == expected

    def test_each_tool_has_description(self):
        tools = asyncio.run(run_mcp.mcp._list_tools())
        for tool in tools:
            assert tool.description, f"Tool {tool.name} has no description"


class TestJobTools:
    """Tests for job management tools."""

    def test_ctx_warning_no_op_when_get_context_raises(self):
        """Outside an MCP tool call, ``get_context()`` raises and the helper
        must suppress that and return without dispatching anywhere."""
        from gco_mcp.tools.jobs import _ctx_warning

        asyncio.run(_ctx_warning("deleting old-job in us-east-1/gco-jobs"))

    def test_ctx_warning_emits_warning_when_context_present(self):
        from gco_mcp.tools import jobs as jobs_mod

        captured: list[str] = []

        class _StubCtx:
            async def warning(self, message: str) -> None:
                captured.append(message)

        with patch("fastmcp.server.dependencies.get_context", return_value=_StubCtx()):
            asyncio.run(jobs_mod._ctx_warning("deleting old-job"))

        assert captured == ["deleting old-job"]

    def test_ctx_warning_swallows_dispatch_failure(self):
        from gco_mcp.tools import jobs as jobs_mod

        class _AngryCtx:
            async def warning(self, message: str) -> None:
                raise RuntimeError("transport closed")

        with patch("fastmcp.server.dependencies.get_context", return_value=_AngryCtx()):
            asyncio.run(jobs_mod._ctx_warning("oh no"))

    def test_list_jobs_all_regions(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout='{"jobs":[]}', stderr="")
            run_mcp.list_jobs()
            cmd = mock.call_args[0][0]
            assert "--all-regions" in cmd

    def test_list_jobs_specific_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout='{"jobs":[]}', stderr="")
            run_mcp.list_jobs(region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "-r" in cmd
            assert "us-east-1" in cmd
            assert "--all-regions" not in cmd

    def test_list_jobs_with_filters(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_jobs(namespace="ml-jobs", status="running")
            cmd = mock.call_args[0][0]
            assert "-n" in cmd
            assert "ml-jobs" in cmd
            assert "-s" in cmd
            assert "running" in cmd

    def test_list_jobs_status_values_match_the_cli(self):
        # The schema and docstring offer exactly the values `gco jobs list
        # --status` accepts; "completed" is not one of them.
        from cli.main import cli

        jobs_list = cli.commands["jobs"].commands["list"]
        option = next(p for p in jobs_list.params if p.name == "status")
        cli_values = set(option.type.choices)

        tool = asyncio.run(run_mcp.mcp.get_tool("list_jobs"))
        schema = tool.parameters["properties"]["status"]
        offered = {
            value for branch in schema.get("anyOf", [schema]) for value in branch.get("enum", [])
        }
        assert offered == cli_values
        assert "completed" not in (tool.description or "")

    def test_submit_job_sqs(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout='{"status":"queued"}', stderr="")
            run_mcp.submit_job_sqs("job.yaml", "us-east-1")
            cmd = mock.call_args[0][0]
            assert "submit-sqs" in cmd
            assert "job.yaml" in cmd
            assert "us-east-1" in cmd

    def test_submit_job_sqs_with_options(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.submit_job_sqs("job.yaml", "us-west-2", namespace="ml", priority=50)
            cmd = mock.call_args[0][0]
            assert "-n" in cmd
            assert "ml" in cmd
            assert "--priority" in cmd
            assert "50" in cmd

    def test_submit_job_sqs_auto_region_lets_the_cli_rank_the_regions(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.submit_job_sqs("job.yaml", auto_region=True, priority=5)
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("jobs") :] == [
                "jobs",
                "submit-sqs",
                "job.yaml",
                "--auto-region",
                "--priority",
                "5",
            ]

    def test_submit_job_sqs_a_local_zone_names_its_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.submit_job_sqs("job.yaml", local_zone="us-west-2-lax-1a")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("jobs") :] == [
                "jobs",
                "submit-sqs",
                "job.yaml",
                "--local-zone",
                "us-west-2-lax-1a",
            ]

    def test_submit_job_sqs_needs_a_region_or_auto_region(self):
        """The CLI would use its default Region; an agent has to choose."""
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            result = run_mcp.submit_job_sqs("job.yaml", namespace="ml")
        document = json.loads(result)
        assert document["code"] == "region_required"
        assert document["parameter"] == "region"
        mock.assert_not_called()

    def test_submit_job_api(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.submit_job_api("job.yaml", namespace="test")
            cmd = mock.call_args[0][0]
            assert "submit" in cmd
            assert "-n" in cmd
            assert "test" in cmd

    def test_submit_job_api_without_namespace(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.submit_job_api("job.yaml")
            cmd = mock.call_args[0][0]
            assert "submit" in cmd
            assert "job.yaml" in cmd
            assert "-n" not in cmd
            assert "--sandbox" not in cmd
            # No Region named: the request stays on the global API.
            assert "-r" not in cmd

    def test_submit_job_api_pins_the_job_to_a_named_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.submit_job_api("job.yaml", region="eu-central-1", namespace="ml")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("submit") :] == [
                "submit",
                "job.yaml",
                "-r",
                "eu-central-1",
                "-n",
                "ml",
            ]

    @pytest.mark.parametrize("tool", ["submit_job_api", "submit_job_sqs"])
    def test_submit_tools_pass_the_nitro_sandbox_mode(self, tool):
        args = ("job.yaml",) if tool == "submit_job_api" else ("job.yaml", "us-east-1")
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            getattr(run_mcp, tool)(*args, sandbox="isolated")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("--sandbox") + 1] == "isolated"

    def test_get_job(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.get_job("my-job", "us-east-1")
            cmd = mock.call_args[0][0]
            assert "get" in cmd
            assert "my-job" in cmd

    def test_get_job_logs(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="log output", stderr="")
            run_mcp.get_job_logs("my-job", "us-east-1", tail=500)
            cmd = mock.call_args[0][0]
            assert "logs" in cmd
            assert "500" in cmd

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"GCO_ENABLE_DESTRUCTIVE_OPERATIONS": "true"})
    async def test_delete_job(self):
        # ``delete_job`` is gated by GCO_ENABLE_DESTRUCTIVE_OPERATIONS — reload
        # so the async wrapper is registered and rebound on ``run_mcp``.
        import importlib

        importlib.reload(run_mcp)
        payload = {
            "deleted": True,
            "job_name": "old-job",
            "namespace": "gco-jobs",
            "region": "us-east-1",
        }
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(
                returncode=0,
                stdout=json.dumps(payload),
                stderr="advisory only",
            )
            result = await run_mcp.delete_job("old-job", "us-east-1")
            assert json.loads(result) == payload
            cmd = mock.call_args[0][0]
            assert "delete" in cmd
            assert "-y" in cmd

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"GCO_ENABLE_DESTRUCTIVE_OPERATIONS": "true"})
    async def test_delete_job_failure_preserves_error_envelope(self):
        import importlib

        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as run:
            run.return_value = MagicMock(returncode=2, stdout="", stderr="delete denied")
            result = await run_mcp.delete_job("old-job", "us-east-1")

        assert json.loads(result) == {"error": "delete denied", "exit_code": 2}

    def test_get_job_events(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.get_job_events("my-job", "us-east-1")
            cmd = mock.call_args[0][0]
            assert "events" in cmd

    def test_get_job_pods(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.get_job_pods("my-job", "us-west-2", namespace="ml-jobs")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("pods") + 1] == "my-job"
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-west-2"]
            assert cmd[cmd.index("-n") : cmd.index("-n") + 2] == ["-n", "ml-jobs"]

    def test_get_pod_logs_with_container(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.get_pod_logs(
                "my-job",
                "my-job-abc12",
                "us-east-1",
                namespace="ml-jobs",
                tail=250,
                container="trainer",
            )
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("pod-logs") + 1 : cmd.index("pod-logs") + 3] == [
                "my-job",
                "my-job-abc12",
            ]
            assert cmd[cmd.index("--tail") : cmd.index("--tail") + 2] == ["--tail", "250"]
            assert cmd[cmd.index("--container") : cmd.index("--container") + 2] == [
                "--container",
                "trainer",
            ]

    def test_get_pod_logs_without_container(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.get_pod_logs("my-job", "my-job-abc12", "us-east-1")
            cmd = mock.call_args[0][0]
            assert "--container" not in cmd

    def test_get_job_metrics(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.get_job_metrics("my-job", "eu-west-1")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("metrics") + 1] == "my-job"
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "eu-west-1"]

    def test_retry_job_is_non_interactive(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.retry_job("failed-job", "us-east-2", namespace="batch")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("retry") + 1] == "failed-job"
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-2"]
            assert cmd[cmd.index("-n") : cmd.index("-n") + 2] == ["-n", "batch"]
            assert "--yes" in cmd

    def test_cluster_health_all(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cluster_health()
            cmd = mock.call_args[0][0]
            assert "--all-regions" in cmd

    def test_cluster_health_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cluster_health(region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "-r" in cmd
            assert "--all-regions" not in cmd

    def test_queue_status(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.queue_status()
            cmd = mock.call_args[0][0]
            assert "queue-status" in cmd

    def test_queue_status_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.queue_status(region="us-west-2")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-west-2"]
            assert "--all-regions" not in cmd

    def test_queue_status_with_an_unreadable_region_fails_and_returns_the_others(self):
        # `gco jobs queue-status --all-regions` prints the readable regions,
        # names each unreadable one on stderr and exits 1; the tool's region
        # description says so, as list_jobs' does.
        answered = [{"region": "us-east-1", "messages_available": 2, "dlq_messages": 0}]
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(
                returncode=1, stdout=json.dumps(answered), stderr="✗ us-west-2: queue absent"
            )
            result = json.loads(run_mcp.queue_status())

        assert result == {"error": "✗ us-west-2: queue absent", "exit_code": 1, "output": answered}
        tool = asyncio.run(run_mcp.mcp.get_tool("queue_status"))
        described = " ".join(tool.parameters["properties"]["region"]["description"].split())
        assert "a region that cannot be read is named in ``error`` and fails the call" in described
        assert "statuses returned under ``output``" in described

    def test_get_job_validation_policy(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.get_job_validation_policy("eu-west-1")
            cmd = mock.call_args[0][0]
            assert "policy" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "eu-west-1"]

    def test_check_job_policy_minimal(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.check_job_policy("manifest.yaml")
            cmd = mock.call_args[0][0]
            assert "check-policy" in cmd
            assert "manifest.yaml" in cmd
            assert "-r" not in cmd
            assert "-n" not in cmd
            assert "--offline" not in cmd

    def test_check_job_policy_full_options(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.check_job_policy(
                "manifest.yaml",
                regions=["us-east-1", "us-west-2"],
                namespace="ml-jobs",
                offline=True,
            )
            cmd = mock.call_args[0][0]
            assert cmd.count("-r") == 2
            assert "us-east-1" in cmd
            assert "us-west-2" in cmd
            assert cmd[cmd.index("-n") : cmd.index("-n") + 2] == ["-n", "ml-jobs"]
            assert "--offline" in cmd


class TestCapacityTools:
    """Tests for capacity tools."""

    def test_check_capacity(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.check_capacity("g4dn.xlarge", "us-east-1")
            cmd = mock.call_args[0][0]
            assert "g4dn.xlarge" in cmd
            assert "us-east-1" in cmd

    def test_instance_info(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.instance_info("p5.48xlarge")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("instance-info") + 1] == "p5.48xlarge"
            assert "-r" not in cmd

    def test_instance_info_with_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.instance_info("p5.48xlarge", region="eu-west-1")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "eu-west-1"]

    def test_recommend_capacity(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.recommend_capacity("g5.2xlarge", "us-west-2", fault_tolerance="high")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("recommend") + 1 : cmd.index("recommend") + 3] == [
                "-i",
                "g5.2xlarge",
            ]
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-west-2"]
            assert cmd[cmd.index("-f") : cmd.index("-f") + 2] == ["-f", "high"]

    def test_capacity_status(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.capacity_status()
            cmd = mock.call_args[0][0]
            assert "status" in cmd

    def test_recommend_region_gpu(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.recommend_region(gpu=True)
            cmd = mock.call_args[0][0]
            assert "--gpu" in cmd

    def test_recommend_region_instance(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.recommend_region(instance_type="p4d.24xlarge")
            cmd = mock.call_args[0][0]
            assert "p4d.24xlarge" in cmd

    def test_stay_or_move_with_only_the_data_leaves_the_cli_defaults(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.stay_or_move(data="s3://my-training-data/tokens/")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("capacity") :] == [
                "capacity",
                "stay-or-move",
                "--data",
                "s3://my-training-data/tokens/",
            ]

    def test_stay_or_move_passes_the_job_and_a_known_wait(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.stay_or_move(
                # A key may hold a comma or a space, so URIs are never split.
                data=["s3://bucket-a/train/", "s3://bucket-b/eval, v2/"],
                datasets="imagenet, coco",
                data_size_gb=150000,
                instance_type="p5.48xlarge",
                instance_count=8,
                hours=72,
                regions=["us-east-1", "eu-west-1"],
                # 0 days is a wait (capacity is there now), not a missing one.
                wait_days=0,
                delay_cost_per_day=500,
                copy_days=1.5,
                after_job="archive",
            )
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("capacity") :] == [
                "capacity",
                "stay-or-move",
                "--data",
                "s3://bucket-a/train/",
                "--data",
                "s3://bucket-b/eval, v2/",
                "--dataset",
                "imagenet",
                "--dataset",
                "coco",
                "--data-size-gb",
                "150000",
                "-i",
                "p5.48xlarge",
                "--instance-count",
                "8",
                "--hours",
                "72",
                "-r",
                "us-east-1",
                "-r",
                "eu-west-1",
                "--wait-days",
                "0",
                "--delay-cost-per-day",
                "500",
                "--copy-days",
                "1.5",
                "--after-job",
                "archive",
            ]

    def test_stay_or_move_reads_the_waits_from_capacity_blocks(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.stay_or_move(
                datasets=["imagenet"],
                instance_type="p5",
                regions="us-east-1 us-west-2",
                capacity_blocks=True,
            )
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("capacity") :] == [
                "capacity",
                "stay-or-move",
                "--dataset",
                "imagenet",
                "-i",
                "p5",
                "-r",
                "us-east-1",
                "-r",
                "us-west-2",
                "--capacity-blocks",
            ]

    def test_stay_or_move_offers_the_after_job_choices_of_the_cli(self):
        from cli.capacity.stay_or_move import AFTER_JOB_CHOICES

        tool = getattr(run_mcp.stay_or_move, "fn", run_mcp.stay_or_move)
        hints = typing.get_type_hints(inspect.unwrap(tool))
        assert typing.get_args(hints["after_job"]) == AFTER_JOB_CHOICES

    def test_stay_or_move_defaults_are_the_cli_defaults(self):
        # The tool leaves an option out when its value is the default, so a
        # default that drifted from the CLI's would price a different job.
        from cli.commands.capacity_cmd import stay_or_move as command

        cli_defaults = {option.name: option.default for option in command.params}
        tool = getattr(run_mcp.stay_or_move, "fn", run_mcp.stay_or_move)
        parameters = inspect.signature(inspect.unwrap(tool)).parameters
        for name in ("instance_count", "hours", "delay_cost_per_day", "copy_days", "after_job"):
            assert parameters[name].default == cli_defaults[name], name

    def test_spot_prices(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.spot_prices("g5.xlarge", "us-west-2")
            cmd = mock.call_args[0][0]
            assert "spot-prices" in cmd

    @pytest.mark.asyncio
    async def test_ai_recommend_basic(self):
        # Async, with ten minutes for the gather and the model: the sync tool
        # ran under the two-minute default and kept its child running when
        # the client cancelled.
        with patch("gco_mcp.cli_runner._run_cli_async", new=AsyncMock(return_value="{}")) as mock:
            await run_mcp.ai_recommend(workload="Fine-tuning a 20B parameter LLM")
        cmd = mock.call_args.args
        assert "ai-recommend" in cmd
        assert "-w" in cmd
        assert "Fine-tuning a 20B parameter LLM" in cmd
        assert cmd[-2:] == ("--fault-tolerance", "medium")
        assert mock.call_args.kwargs == {"timeout_seconds": 600}

    @pytest.mark.asyncio
    async def test_ai_recommend_with_options(self):
        with patch("gco_mcp.cli_runner._run_cli_async", new=AsyncMock(return_value="{}")) as mock:
            await run_mcp.ai_recommend(
                workload="Training job",
                instance_type=["p4d.24xlarge", "p5"],
                region="us-east-1, us-west-2",
                gpu=True,
                min_gpus=8,
                min_memory_gb=320,
                fault_tolerance="high",
                max_cost=25.0,
                bedrock_region="eu-west-1",
                data_only=True,
            )
        assert mock.call_args.args == (
            "capacity",
            "ai-recommend",
            "-w",
            "Training job",
            "-i",
            "p4d.24xlarge",
            "-i",
            "p5",
            "-r",
            "us-east-1",
            "-r",
            "us-west-2",
            "--gpu",
            "--min-gpus",
            "8",
            "--min-memory-gb",
            "320",
            "--fault-tolerance",
            "high",
            "--max-cost",
            "25.0",
            "--bedrock-region",
            "eu-west-1",
            "--data-only",
        )

    def test_list_reservations(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_reservations(instance_type="p5.48xlarge", region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "reservations" in cmd
            assert "p5.48xlarge" in cmd
            assert "-r" in cmd

    def test_list_reservations_no_filters(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_reservations()
            cmd = mock.call_args[0][0]
            assert "reservations" in cmd

    def test_reservation_check(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.reservation_check("p4d.24xlarge", regions=["us-east-1"], block_duration=48)
            cmd = mock.call_args[0][0]
            assert "reservation-check" in cmd
            assert "p4d.24xlarge" in cmd
            assert "-r" in cmd
            assert "--block-duration" in cmd
            assert "48" in cmd

    def test_reservation_check_no_blocks(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.reservation_check("g5.48xlarge", include_blocks=False)
            cmd = mock.call_args[0][0]
            assert "reservation-check" in cmd
            assert "--no-blocks" in cmd

    @patch.dict(os.environ, {"GCO_ENABLE_CAPACITY_PURCHASE": "true"})
    def test_reserve_capacity_dry_run(self):
        # Re-register the tool with env var enabled
        import importlib

        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.reserve_capacity("cb-0123456789abcdef0", "us-east-1", dry_run=True)
            cmd = mock.call_args[0][0]
            assert "reserve" in cmd
            assert "cb-0123456789abcdef0" in cmd
            assert "-r" in cmd
            assert "--dry-run" in cmd

    @patch.dict(os.environ, {"GCO_ENABLE_CAPACITY_PURCHASE": "true"})
    def test_reserve_capacity_no_dry_run(self):
        import importlib

        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.reserve_capacity("cb-0123456789abcdef0", "us-east-1")
            cmd = mock.call_args[0][0]
            assert "reserve" in cmd
            assert "--dry-run" not in cmd
            # The child has no terminal, so the CLI's purchase prompt needs -y.
            assert "-y" in cmd


class TestInferenceTools:
    """Tests for inference endpoint tools."""

    def test_deploy_inference_basic(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.deploy_inference("my-llm", "vllm/vllm-openai:v0.17.0")
            cmd = mock.call_args[0][0]
            assert "deploy" in cmd
            assert "my-llm" in cmd
            assert "vllm/vllm-openai:v0.17.0" in cmd

    def test_deploy_inference_with_options(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.deploy_inference(
                "my-llm",
                "img:v1",
                gpu_count=4,
                replicas=2,
                region="us-east-1",
                env_vars=["MODEL=llama3"],
            )
            cmd = mock.call_args[0][0]
            assert "4" in cmd
            assert "2" in cmd
            assert "-r" in cmd
            assert "-e" in cmd
            assert "MODEL=llama3" in cmd
            assert "--framework" not in cmd
            assert not any(token.startswith("--extra-args") for token in cmd)
            # Unset capacity type: no selector flag, so the pods stay unpinned.
            assert "--capacity-type" not in cmd

    def test_deploy_inference_capacity_type_reaches_the_cli_as_two_tokens(self):
        """``--capacity-type <value>`` is appended only when the parameter is set."""
        for value in ("spot", "on-demand", "hyperpod"):
            with patch("gco_mcp.cli_runner.subprocess.run") as mock:
                mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
                run_mcp.deploy_inference("my-llm", "img:v1", capacity_type=value)
                cmd = mock.call_args[0][0]
                assert cmd[cmd.index("--capacity-type") + 1] == value
                assert cmd.count("--capacity-type") == 1

    def test_deploy_inference_passes_framework_and_extra_args_as_single_tokens(self):
        """A token that starts with ``--`` must reach the CLI as a value, not an option."""
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.deploy_inference(
                "triton-models",
                "nvcr.io/nvidia/tritonserver:26.09-py3",
                framework="vllm",
                extra_args=["tritonserver", "--model-repository=/models/triton-models"],
            )
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("--framework") + 1] == "vllm"
            assert "--extra-args=tritonserver" in cmd
            assert "--extra-args=--model-repository=/models/triton-models" in cmd

    def test_list_inference_endpoints(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_inference_endpoints(state="running")
            cmd = mock.call_args[0][0]
            assert "--state" in cmd
            assert "running" in cmd

    def test_inference_status(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.inference_status("my-llm")
            cmd = mock.call_args[0][0]
            assert "status" in cmd
            assert "my-llm" in cmd

    def test_scale_inference(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.scale_inference("my-llm", 5)
            cmd = mock.call_args[0][0]
            assert "scale" in cmd
            assert "5" in cmd

    def test_update_inference_image(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.update_inference_image("my-llm", "img:v2")
            cmd = mock.call_args[0][0]
            assert "update-image" in cmd
            assert "img:v2" in cmd

    def test_stop_inference(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.stop_inference("my-llm")
            cmd = mock.call_args[0][0]
            assert "stop" in cmd
            assert "-y" in cmd

    def test_start_inference(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.start_inference("my-llm")
            cmd = mock.call_args[0][0]
            assert "start" in cmd

    def test_add_inference_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.add_inference_region("my-llm", "us-west-2")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("inference") :][:4] == [
                "inference",
                "add-region",
                "my-llm",
                "us-west-2",
            ]

    def test_remove_inference_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.remove_inference_region("my-llm", "us-west-2")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("inference") :][:5] == [
                "inference",
                "remove-region",
                "my-llm",
                "us-west-2",
                "-y",
            ]

    def test_configure_mooncake_store(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.configure_mooncake_store(
                "my-llm",
                cold_tier=True,
                offload="disk",
                global_segment_size=1_048_576,
                local_buffer_size=262_144,
                enabled=True,
            )
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("configure-store") + 1] == "my-llm"
            assert "--cold-tier" in cmd
            assert cmd[cmd.index("--offload") : cmd.index("--offload") + 2] == [
                "--offload",
                "disk",
            ]
            assert cmd[
                cmd.index("--global-segment-size") : cmd.index("--global-segment-size") + 2
            ] == ["--global-segment-size", "1048576"]
            assert cmd[cmd.index("--local-buffer-size") : cmd.index("--local-buffer-size") + 2] == [
                "--local-buffer-size",
                "262144",
            ]
            assert "--enable-store" in cmd

    def test_configure_mooncake_store_requires_a_change(self):
        with pytest.raises(ValueError, match="At least one Mooncake store setting"):
            run_mcp.configure_mooncake_store("my-llm")

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"GCO_ENABLE_DESTRUCTIVE_OPERATIONS": "true"})
    async def test_delete_inference(self):
        # ``delete_inference`` is gated by GCO_ENABLE_DESTRUCTIVE_OPERATIONS —
        # reload so the async wrapper is registered and rebound on ``run_mcp``.
        import importlib

        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.delete_inference("my-llm")
            cmd = mock.call_args[0][0]
            assert "delete" in cmd
            assert "-y" in cmd

    def test_canary_deploy(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.canary_deploy("my-llm", "img:v2", weight=25)
            cmd = mock.call_args[0][0]
            assert "canary" in cmd
            assert "25" in cmd

    def test_promote_canary(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.promote_canary("my-llm")
            cmd = mock.call_args[0][0]
            assert "promote" in cmd
            assert "-y" in cmd

    def test_rollback_canary(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.rollback_canary("my-llm")
            cmd = mock.call_args[0][0]
            assert "rollback" in cmd
            assert "-y" in cmd

    def test_invoke_inference_basic(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout='{"choices":[]}', stderr="")
            run_mcp.invoke_inference("my-llm", "Hello world")
            cmd = mock.call_args[0][0]
            assert "invoke" in cmd
            assert "my-llm" in cmd
            assert "-p" in cmd
            assert "Hello world" in cmd

    def test_invoke_inference_with_options(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.invoke_inference(
                "my-llm", "test", max_tokens=200, api_path="/v1/completions", region="us-east-1"
            )
            cmd = mock.call_args[0][0]
            assert "200" in cmd
            assert "--path" in cmd
            assert "/v1/completions" in cmd
            assert "-r" in cmd
            assert "us-east-1" in cmd

    def test_invoke_inference_is_buffered(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.invoke_inference("my-llm", "test")
            cmd = mock.call_args[0][0]
            assert "--stream" not in cmd

    def test_chat_inference_basic(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.chat_inference("my-llm", [{"role": "user", "content": "Hi"}])
            cmd = mock.call_args[0][0]
            assert "invoke" in cmd
            assert "my-llm" in cmd
            assert "-d" in cmd
            assert "/v1/chat/completions" in cmd

    def test_chat_inference_with_options(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.chat_inference(
                "my-llm",
                [
                    {"role": "system", "content": "You are helpful"},
                    {"role": "user", "content": "Hi"},
                ],
                max_tokens=512,
                temperature=0.7,
                region="eu-west-1",
            )
            cmd = mock.call_args[0][0]
            assert "-r" in cmd
            assert "eu-west-1" in cmd
            # Verify temperature is in the JSON body
            data_arg_idx = cmd.index("-d") + 1
            import json

            body = json.loads(cmd[data_arg_idx])
            assert body["temperature"] == 0.7
            assert body["max_tokens"] == 512
            assert len(body["messages"]) == 2

    def test_chat_inference_is_buffered(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.chat_inference(
                "my-llm",
                [{"role": "user", "content": "Hi"}],
            )
            cmd = mock.call_args[0][0]
            assert "--stream" not in cmd
            data_arg_idx = cmd.index("-d") + 1
            import json

            body = json.loads(cmd[data_arg_idx])
            assert "stream" not in body

    def test_inference_health(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.inference_health("my-llm")
            cmd = mock.call_args[0][0]
            assert "health" in cmd
            assert "my-llm" in cmd

    def test_inference_health_with_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.inference_health("my-llm", region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "-r" in cmd
            assert "us-east-1" in cmd

    def test_list_endpoint_models(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_endpoint_models("my-llm")
            cmd = mock.call_args[0][0]
            assert "models" in cmd
            assert "my-llm" in cmd

    def test_list_endpoint_models_with_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_endpoint_models("my-llm", region="eu-west-1")
            cmd = mock.call_args[0][0]
            assert "-r" in cmd
            assert "eu-west-1" in cmd


class TestCostTools:
    """Tests for cost tracking tools."""

    def test_cost_summary(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_summary(days=7)
            cmd = mock.call_args[0][0]
            assert "summary" in cmd
            assert "7" in cmd

    def test_cost_by_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_by_region()
            cmd = mock.call_args[0][0]
            assert "regions" in cmd

    def test_cost_trend(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_trend(days=7)
            cmd = mock.call_args[0][0]
            assert "trend" in cmd
            assert "7" in cmd

    def test_cost_workloads_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_workloads(region="ap-southeast-1")
            cmd = mock.call_args[0][0]
            assert "workloads" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "ap-southeast-1"]

    def test_cost_forecast(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_forecast(days_ahead=60)
            cmd = mock.call_args[0][0]
            assert "forecast" in cmd
            assert "60" in cmd

    def test_cost_allocation_status(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_allocation_status(extra_tags=["Environment"])
            cmd = mock.call_args[0][0]
            assert "allocation" in cmd
            assert "status" in cmd
            assert cmd[cmd.index("-t") : cmd.index("-t") + 2] == ["-t", "Environment"]

    def test_cost_allocation_activate_defaults(self):
        """The tool always passes -y — the MCP call is the confirmation."""
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_allocation_activate()
            cmd = mock.call_args[0][0]
            assert "allocation" in cmd
            assert "activate" in cmd
            assert "-y" in cmd
            assert "--backfill-from" not in cmd

    def test_cost_allocation_activate_backfill(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_allocation_activate(backfill_from="2026-01-01")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("--backfill-from") : cmd.index("--backfill-from") + 2] == [
                "--backfill-from",
                "2026-01-01",
            ]

    def test_cost_k8s_namespaces(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_k8s_namespaces(days=30, region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "k8s" in cmd
            assert "namespaces" in cmd
            assert "30" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]

    def test_cost_k8s_regions(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_k8s_regions(days=30)
            cmd = mock.call_args[0][0]
            assert "k8s" in cmd
            assert "regions" in cmd
            assert "30" in cmd

    def test_cost_k8s_trend(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_k8s_trend(days=2, granularity="hourly", namespace="gco-jobs")
            cmd = mock.call_args[0][0]
            assert "trend" in cmd
            assert cmd[cmd.index("--granularity") : cmd.index("--granularity") + 2] == [
                "--granularity",
                "hourly",
            ]
            assert cmd[cmd.index("-n") : cmd.index("-n") + 2] == ["-n", "gco-jobs"]

    def test_cost_k8s_top(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_k8s_top(limit=5, by="region", days=30)
            cmd = mock.call_args[0][0]
            assert "top" in cmd
            assert cmd[cmd.index("--by") : cmd.index("--by") + 2] == ["--by", "region"]
            assert cmd[cmd.index("-n") : cmd.index("-n") + 2] == ["-n", "5"]

    def test_cost_report_status(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_report_status(region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "report" in cmd
            assert "status" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]

    def test_cost_report_list(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_report_list(adhoc=True, limit=50)
            cmd = mock.call_args[0][0]
            assert "report" in cmd
            assert "list" in cmd
            assert "--adhoc" in cmd
            assert cmd[cmd.index("-l") : cmd.index("-l") + 2] == ["-l", "50"]

    def test_cost_report_generate(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.cost_report_generate(region="us-east-1", window_hours=48)
            cmd = mock.call_args[0][0]
            assert "generate" in cmd
            assert cmd[cmd.index("--window-hours") : cmd.index("--window-hours") + 2] == [
                "--window-hours",
                "48",
            ]
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]


class TestInfraTools:
    """Tests for infrastructure tools."""

    def test_list_stacks(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="stacks", stderr="")
            run_mcp.list_stacks()
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "list" in cmd

    def test_stack_status(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.stack_status("gco-us-east-1", "us-east-1")
            cmd = mock.call_args[0][0]
            assert "gco-us-east-1" in cmd
            assert "us-east-1" in cmd

    def test_fsx_status(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.fsx_status()
            cmd = mock.call_args[0][0]
            assert "fsx" in cmd
            assert "status" in cmd

    @pytest.mark.asyncio
    async def test_addons_status_all_regions(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.addons_status(all_regions=True)
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("addons") : cmd.index("addons") + 2] == ["addons", "status"]
            assert "--all-regions" in cmd
            assert "-r" not in cmd


class TestNewParityWrappers:
    """Focused argv coverage for parity wrappers outside the core sync classes."""

    @pytest.mark.asyncio
    async def test_analytics_status(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.analytics_status()
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("analytics") : cmd.index("analytics") + 2] == [
                "analytics",
                "status",
            ]

    @pytest.mark.asyncio
    async def test_fleet_status_default_argv(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.fleet_status()
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("status")] == "status"
            assert "-r" not in cmd
            assert "--with-costs" not in cmd
            assert "--with-nodepools" not in cmd

    @pytest.mark.asyncio
    async def test_fleet_status_region_and_optional_flags(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.fleet_status(region="us-east-1", with_costs=True, with_nodepools=True)
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("-r") + 1] == "us-east-1"
            assert "--with-costs" in cmd
            assert "--with-nodepools" in cmd

    @pytest.mark.asyncio
    @patch.dict(os.environ, {"GCO_ENABLE_INFRASTRUCTURE_DEPLOY": "true"})
    async def test_addons_install_all_regions(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.addons_install(all_regions=True)
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("addons") : cmd.index("addons") + 2] == ["addons", "install"]
            assert "--all-regions" in cmd
            assert "-r" not in cmd

    @patch.dict(os.environ, {"GCO_ENABLE_DESTRUCTIVE_OPERATIONS": "true"})
    def test_task_prune_is_bounded_and_non_interactive(self):
        importlib.reload(run_mcp)
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.task_prune(keep=25)
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("prune") + 1 : cmd.index("prune") + 3] == ["--keep", "25"]
            assert "--yes" in cmd


class TestStorageTools:
    """Tests for storage tools."""

    def test_list_storage_contents(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_storage_contents("us-east-1")
            cmd = mock.call_args[0][0]
            assert "ls" in cmd
            assert "us-east-1" in cmd

    def test_list_storage_contents_with_path(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_storage_contents("us-east-1", path="/outputs")
            cmd = mock.call_args[0][0]
            assert "/outputs" in cmd

    def test_list_file_systems(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_file_systems()
            cmd = mock.call_args[0][0]
            assert "list" in cmd


class TestModelTools:
    """Tests for model weight tools."""

    def test_list_models(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.list_models()
            cmd = mock.call_args[0][0]
            assert "models" in cmd
            assert "list" in cmd

    def test_get_model_uri(self):
        payload = {"model_name": "llama3-8b", "s3_uri": "s3://bucket/model"}
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(
                returncode=0,
                stdout=json.dumps(payload),
                stderr="",
            )
            result = run_mcp.get_model_uri("llama3-8b")
            cmd = mock.call_args[0][0]
            assert "uri" in cmd
            assert "llama3-8b" in cmd
            assert json.loads(result) == payload


class TestResourceRegistration:
    """Verify documentation and source code resources are registered."""

    def test_static_resource_count(self):
        resources = asyncio.run(run_mcp.mcp.list_resources())
        # docs://index, docs://README, docs://QUICKSTART, docs://TENETS,
        # docs://CONTRIBUTING,
        # docs://examples/README, docs://examples/guide, docs://adr/index,
        # source://index,
        # k8s://manifests/index, iam://policies/index,
        # infra://index, infra://helm/charts.yaml,
        # demos://index, clients://index, scripts://index,
        # ci://index, tests://index,
        # config://index, config://cdk.json, config://env-vars,
        # images://index, images://replication/status,
        # plus three always-on self-introspection resources:
        # mcp://gco/tools/index, mcp://gco/resources/index, mcp://gco/feature-flags.
        assert len(resources) == 26

    def test_static_resource_uris(self):
        resources = asyncio.run(run_mcp.mcp.list_resources())
        uris = {str(r.uri) for r in resources}
        assert "docs://gco/index" in uris
        assert "docs://gco/README" in uris
        assert "docs://gco/QUICKSTART" in uris
        assert "docs://gco/TENETS" in uris
        assert "docs://gco/CONTRIBUTING" in uris
        assert "docs://gco/examples/README" in uris
        assert "docs://gco/examples/guide" in uris
        assert "docs://gco/adr/index" in uris
        assert "source://gco/index" in uris
        assert "k8s://gco/manifests/index" in uris
        assert "iam://gco/policies/index" in uris
        assert "infra://gco/index" in uris
        assert "demos://gco/index" in uris
        assert "clients://gco/index" in uris
        assert "scripts://gco/index" in uris
        assert "ci://gco/index" in uris
        assert "tests://gco/index" in uris
        assert "config://gco/index" in uris
        assert "config://gco/cdk.json" in uris
        assert "config://gco/feature-toggles" not in uris
        assert "config://gco/env-vars" in uris
        assert "images://gco/index" in uris
        assert "images://gco/replication/status" in uris

    def test_resource_template_count(self):
        templates = asyncio.run(run_mcp.mcp.list_resource_templates())
        # docs/{doc_name}, docs/by-topic/{topic}, docs/by-related/{doc_name},
        # docs/packages/{package_name}, docs/adr/{adr_id},
        # examples/{example_name}, examples/by-category/{category},
        # examples/by-use-case/{use_case}, config/{filename}, file/{filepath},
        # k8s/manifests/{filename}, iam/policies/{filename}, infra/dockerfiles/{filename},
        # demos/{filename}, clients/{filename}, scripts/{filename},
        # ci/workflows, ci/actions, ci/scripts, ci/templates,
        # ci/codeql, ci/kind, ci/config,
        # tests/{filepath}, images/{name}/tags, images/{name}/{tag},
        # gco://jobs/{job_name} (legacy fail-closed) and
        # gco://jobs/{region}/{job_name}, gco://inference/{endpoint_name},
        # gco://k8s/{namespace}/{kind}/{name} (legacy fail-closed) and
        # gco://k8s/{region}/{namespace}/{kind}/{name},
        # gco://cluster/{region}/topology,
        # costs://gco/summary/{days_window}, tasks://gco/{task_id},
        # mcp://gco/tools/{tool_name} (always-on self-introspection template).
        # mission://sessions/{session_id}, mission://sessions/{session_id}/report,
        # and mission://sessions/{session_id}/audit-replay register only when
        # GCO_ENABLE_MISSION (or the umbrella flag) is set; accept either count
        # to avoid coupling this assertion to whichever gating env the rest of
        # the suite happens to leave behind.
        assert len(templates) in (35, 38)

    def test_resource_template_uris(self):
        templates = asyncio.run(run_mcp.mcp.list_resource_templates())
        uris = {t.uri_template for t in templates}
        assert "docs://gco/docs/{doc_name}" in uris
        assert "docs://gco/packages/{package_name}" in uris
        assert "docs://gco/adr/{adr_id}" in uris
        assert "docs://gco/examples/{example_name}" in uris
        assert "source://gco/config/{filename}" in uris
        assert "source://gco/file/{filepath*}" in uris
        assert "demos://gco/{filename}" in uris
        assert "clients://gco/{filename}" in uris
        assert "scripts://gco/{filename}" in uris
        # ci:// resource templates — index lives at the static uri above.
        assert "ci://gco/workflows/{filename}" in uris
        assert "ci://gco/actions/{action_name}" in uris
        assert "ci://gco/scripts/{filename}" in uris
        assert "ci://gco/templates/{filename}" in uris
        assert "ci://gco/codeql/{filename}" in uris
        assert "ci://gco/kind/{filename}" in uris
        assert "ci://gco/config/{filename}" in uris
        # Image registry templates added by phase 10.
        assert "images://gco/{name}/tags" in uris
        assert "images://gco/{name}/{tag}" in uris
        # Live-state resource templates.
        assert "gco://jobs/{job_name}" in uris
        assert "gco://jobs/{region}/{job_name}" in uris
        assert "gco://inference/{endpoint_name}" in uris
        assert "gco://k8s/{namespace}/{kind}/{name}" in uris
        assert "gco://k8s/{region}/{namespace}/{kind}/{name}" in uris
        assert "gco://cluster/{region}/topology" in uris
        assert "costs://gco/summary/{days_window}" in uris
        assert "tasks://gco/{task_id}" in uris


class TestDocResources:
    """Tests for documentation resources."""

    def test_docs_index_contains_sections(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/index"))
        content = result.contents[0].content
        assert "Resource Index" in content
        assert "docs://gco/docs/ARCHITECTURE" in content
        assert "docs://gco/examples/" in content

    def test_docs_index_contains_new_resource_groups(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/index"))
        content = result.contents[0].content
        assert "demos://gco/index" in content
        assert "clients://gco/index" in content
        assert "scripts://gco/index" in content

    def test_docs_index_categorizes_examples(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/index"))
        content = result.contents[0].content
        assert "### Jobs & Training" in content
        assert "### Inference" in content
        assert "### Schedulers" in content

    def test_docs_index_contains_quickstart_and_contributing(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/index"))
        content = result.contents[0].content
        assert "docs://gco/QUICKSTART" in content
        assert "docs://gco/CONTRIBUTING" in content
        assert "docs://gco/examples/README" in content

    def test_readme_resource_returns_content(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/README"))
        content = result.contents[0].content
        assert "GCO" in content
        assert len(content) > 100

    def test_quickstart_resource_returns_content(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/QUICKSTART"))
        content = result.contents[0].content
        assert len(content) > 100

    def test_contributing_resource_returns_content(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/CONTRIBUTING"))
        content = result.contents[0].content
        assert len(content) > 100

    def test_examples_readme_returns_content(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/examples/README"))
        content = result.contents[0].content
        assert "Example" in content or "example" in content
        assert len(content) > 100

    def test_doc_resource_reads_existing_doc(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/docs/CLI"))
        content = result.contents[0].content
        assert len(content) > 100

    def test_doc_resource_missing_returns_available(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/docs/NONEXISTENT"))
        content = result.contents[0].content
        assert "not found" in content
        assert "Available" in content

    def test_example_resource_reads_existing(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/examples/simple-job"))
        content = result.contents[0].content
        assert len(content) > 10

    def test_example_resource_missing_returns_available(self):
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/examples/nonexistent"))
        content = result.contents[0].content
        assert "not found" in content


class TestSourceResources:
    """Tests for source code resources."""

    def test_source_index_contains_packages(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/index"))
        content = result.contents[0].content
        assert "Source Code Index" in content
        assert "gco/" in content
        assert "cli/" in content

    def test_source_index_contains_new_packages(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/index"))
        content = result.contents[0].content
        assert "scripts/" in content
        assert "demo/" in content
        assert "service_images/" in content

    def test_source_index_lists_config_files(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/index"))
        content = result.contents[0].content
        assert "source://gco/config/pyproject.toml" in content
        # A logical name whose real file lives under .github/config/ — the index
        # advertises the stable URI, not the on-disk location.
        assert "source://gco/config/.yamllint.yml" in content
        assert "source://gco/config/.pre-commit-config.yaml" in content

    def test_source_index_lists_files(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/index"))
        content = result.contents[0].content
        assert "source://gco/file/" in content

    def test_config_resource_reads_pyproject(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/config/pyproject.toml"))
        content = result.contents[0].content
        assert "gco-cli" in content

    def test_config_resource_reads_pre_commit(self):
        result = asyncio.run(
            run_mcp.mcp.read_resource("source://gco/config/.pre-commit-config.yaml")
        )
        content = result.contents[0].content
        assert len(content) > 10

    def test_config_resource_reads_checkov(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/config/.checkov.yaml"))
        content = result.contents[0].content
        assert len(content) > 5

    def test_config_resource_rejects_unknown(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/config/secret.env"))
        content = result.contents[0].content
        assert "Not available" in content

    def test_file_resource_reads_source(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/file/cli/main.py"))
        content = result.contents[0].content
        assert "import" in content
        assert len(content) > 50

    def test_file_resource_reads_shell_script(self):
        result = asyncio.run(
            run_mcp.mcp.read_resource("source://gco/file/scripts/install-cli-container.sh")
        )
        content = result.contents[0].content
        assert len(content) > 50

    def test_file_resource_reads_markdown(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/file/demo/README.md"))
        content = result.contents[0].content
        assert len(content) > 50

    def test_file_resource_missing_file(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/file/cli/nonexistent.py"))
        content = result.contents[0].content
        assert "not found" in content

    def test_file_resource_rejects_bad_extension(self):
        result = asyncio.run(run_mcp.mcp.read_resource("source://gco/file/images/README.png"))
        content = result.contents[0].content
        assert "not served" in content or "not found" in content

    def test_file_resource_blocks_skipped_dirs(self):
        result = asyncio.run(
            run_mcp.mcp.read_resource("source://gco/file/cli/__pycache__/anything")
        )
        content = result.contents[0].content
        assert "denied" in content.lower()

    def test_file_resource_blocks_path_traversal(self):
        """Path traversal is blocked: FastMCP normalises URI segments so ../../
        collapses before reaching the handler, and the handler's resolve() +
        startswith check catches anything that still escapes."""
        import pytest
        from fastmcp.exceptions import NotFoundError

        # FastMCP normalises the URI, collapsing ../.. so the path no longer
        # matches the file/{filepath*} template — raises NotFoundError.
        with pytest.raises(NotFoundError):
            asyncio.run(run_mcp.mcp.read_resource("source://gco/file/../../etc/passwd"))


class TestDemoResources:
    """Tests for demo and walkthrough resources."""

    def test_demos_index_contains_walkthroughs(self):
        result = asyncio.run(run_mcp.mcp.read_resource("demos://gco/index"))
        content = result.contents[0].content
        assert "Walkthrough" in content
        assert "demos://gco/DEMO_WALKTHROUGH" in content
        assert "demos://gco/INFERENCE_WALKTHROUGH" in content
        assert "demos://gco/LIVE_DEMO" in content

    def test_demos_index_contains_scripts(self):
        result = asyncio.run(run_mcp.mcp.read_resource("demos://gco/index"))
        content = result.contents[0].content
        assert "demos://gco/live_demo.py" in content
        assert "demos://gco/lib_demo.py" in content

    def test_demo_reads_walkthrough_with_md_fallback(self):
        result = asyncio.run(run_mcp.mcp.read_resource("demos://gco/DEMO_WALKTHROUGH"))
        content = result.contents[0].content
        assert len(content) > 100

    def test_demo_reads_inference_walkthrough(self):
        result = asyncio.run(run_mcp.mcp.read_resource("demos://gco/INFERENCE_WALKTHROUGH"))
        content = result.contents[0].content
        assert len(content) > 100

    def test_demo_reads_live_demo_docs(self):
        result = asyncio.run(run_mcp.mcp.read_resource("demos://gco/LIVE_DEMO"))
        content = result.contents[0].content
        assert len(content) > 100

    def test_demo_reads_live_demo_script(self):
        result = asyncio.run(run_mcp.mcp.read_resource("demos://gco/live_demo.py"))
        content = result.contents[0].content
        assert len(content) > 50

    def test_demo_reads_lib_script(self):
        result = asyncio.run(run_mcp.mcp.read_resource("demos://gco/lib_demo.py"))
        content = result.contents[0].content
        assert len(content) > 50

    def test_demo_reads_readme(self):
        result = asyncio.run(run_mcp.mcp.read_resource("demos://gco/README.md"))
        content = result.contents[0].content
        assert "Demo" in content

    def test_demo_missing_returns_available(self):
        result = asyncio.run(run_mcp.mcp.read_resource("demos://gco/nonexistent.sh"))
        content = result.contents[0].content
        assert "not found" in content
        assert "Available" in content


class TestClientResources:
    """Tests for API client example resources."""

    def test_clients_index_contains_examples(self):
        result = asyncio.run(run_mcp.mcp.read_resource("clients://gco/index"))
        content = result.contents[0].content
        assert "Client Examples" in content
        assert "clients://gco/README" in content
        assert "python_boto3_example.py" in content
        assert "aws_cli_examples.sh" in content
        assert "curl_sigv4_proxy_example.sh" in content

    def test_client_reads_python_example(self):
        result = asyncio.run(run_mcp.mcp.read_resource("clients://gco/python_boto3_example.py"))
        content = result.contents[0].content
        assert len(content) > 50

    def test_client_reads_shell_example(self):
        result = asyncio.run(run_mcp.mcp.read_resource("clients://gco/aws_cli_examples.sh"))
        content = result.contents[0].content
        assert len(content) > 50

    def test_client_reads_curl_example(self):
        result = asyncio.run(run_mcp.mcp.read_resource("clients://gco/curl_sigv4_proxy_example.sh"))
        content = result.contents[0].content
        assert len(content) > 50

    def test_client_reads_readme_with_fallback(self):
        result = asyncio.run(run_mcp.mcp.read_resource("clients://gco/README"))
        content = result.contents[0].content
        assert "Client" in content or "API" in content
        assert len(content) > 100

    def test_client_missing_returns_available(self):
        result = asyncio.run(run_mcp.mcp.read_resource("clients://gco/nonexistent.py"))
        content = result.contents[0].content
        assert "not found" in content
        assert "Available" in content


class TestScriptResources:
    """Tests for utility script resources."""

    def test_scripts_index_contains_scripts(self):
        result = asyncio.run(run_mcp.mcp.read_resource("scripts://gco/index"))
        content = result.contents[0].content
        assert "Utility Scripts" in content
        assert "scripts://gco/README" in content
        assert "install-cli-container.sh" in content
        assert "bump_version.py" in content

    def test_script_reads_shell_script(self):
        result = asyncio.run(run_mcp.mcp.read_resource("scripts://gco/install-cli-container.sh"))
        content = result.contents[0].content
        assert len(content) > 50

    def test_script_reads_python_script(self):
        result = asyncio.run(run_mcp.mcp.read_resource("scripts://gco/bump_version.py"))
        content = result.contents[0].content
        assert len(content) > 50

    def test_script_reads_readme_with_fallback(self):
        result = asyncio.run(run_mcp.mcp.read_resource("scripts://gco/README"))
        content = result.contents[0].content
        assert "Scripts" in content or "scripts" in content
        assert len(content) > 50

    def test_script_missing_returns_available(self):
        result = asyncio.run(run_mcp.mcp.read_resource("scripts://gco/nonexistent.sh"))
        content = result.contents[0].content
        assert "not found" in content
        assert "Available" in content


class TestInfraResources:
    """Tests for infrastructure resources."""

    def test_infra_index_contains_security_section(self):
        result = asyncio.run(run_mcp.mcp.read_resource("infra://gco/index"))
        content = result.contents[0].content
        assert "Security" in content or "Linting" in content
        assert ".checkov.yaml" in content
        assert ".gitleaks.toml" in content

    def test_infra_index_contains_dockerfile_readme(self):
        result = asyncio.run(run_mcp.mcp.read_resource("infra://gco/index"))
        content = result.contents[0].content
        assert "infra://gco/dockerfiles/README.md" in content

    def test_infra_index_references_related_resources(self):
        result = asyncio.run(run_mcp.mcp.read_resource("infra://gco/index"))
        content = result.contents[0].content
        assert "scripts://gco/index" in content
        assert "demos://gco/index" in content

    def test_infra_dockerfile_readme(self):
        result = asyncio.run(run_mcp.mcp.read_resource("infra://gco/dockerfiles/README.md"))
        content = result.contents[0].content
        assert len(content) > 10

    def test_infra_dockerfile_unknown_filename_returns_available_list(self):
        """Reading ``infra://gco/dockerfiles/<missing>`` returns the available list.

        Pins the file-not-found branch in
        ``gco_mcp/resources/infra.py::dockerfile_resource``: the resource
        returns ``"File 'X' not found. Available:\\n..."`` rather than
        raising, so a tool-only client gets a guiding string body
        rather than an opaque transport error.
        """
        result = asyncio.run(
            run_mcp.mcp.read_resource("infra://gco/dockerfiles/nonexistent-zzz-file"),
        )
        content = result.contents[0].content
        assert "not found" in content
        assert "Available:" in content

    def test_infra_helm_charts_resource_returns_real_yaml(self):
        """``infra://gco/helm/charts.yaml`` reads the on-disk file verbatim.

        Exercises the happy path of ``helm_charts_resource``. The
        not-found branch (line 65) is untestable in this configuration
        because the file ships with the repo, but the read path needed
        coverage and was missing it.
        """
        result = asyncio.run(run_mcp.mcp.read_resource("infra://gco/helm/charts.yaml"))
        content = result.contents[0].content
        # The charts.yaml is real YAML keyed by chart name; assert
        # loose shape rather than pinning specific chart names that
        # could legitimately drift.
        assert len(content) > 10
        # Some line in the file must be valid YAML key syntax.
        assert ":" in content


class TestCIResources:
    """Tests for the ci:// resource group (``.github/`` tree).

    Each test reads a real file under ``.github/`` so a broken resolver or
    a rename in the repo will fail the suite — we don't stub the filesystem.
    """

    def test_ci_index_lists_workflows_section(self):
        result = asyncio.run(run_mcp.mcp.read_resource("ci://gco/index"))
        content = result.contents[0].content
        assert "# GitHub Actions & CI Configuration" in content
        # Section header and at least one real workflow file must show up.
        assert "## Workflows" in content
        assert "ci://gco/workflows/unit-tests.yml" in content

    def test_ci_index_lists_composite_actions(self):
        result = asyncio.run(run_mcp.mcp.read_resource("ci://gco/index"))
        content = result.contents[0].content
        assert "## Composite Actions" in content
        assert "ci://gco/actions/build-lambda-package" in content

    def test_ci_index_lists_scripts(self):
        result = asyncio.run(run_mcp.mcp.read_resource("ci://gco/index"))
        content = result.contents[0].content
        assert "## Scripts" in content
        assert "ci://gco/scripts/dependency_scan.py" in content

    def test_ci_index_lists_templates(self):
        result = asyncio.run(run_mcp.mcp.read_resource("ci://gco/index"))
        content = result.contents[0].content
        assert "## Issue & PR Templates" in content
        assert "ci://gco/templates/bug_report.md" in content
        assert "ci://gco/templates/pull_request_template.md" in content

    def test_ci_index_lists_policy_and_automation(self):
        result = asyncio.run(run_mcp.mcp.read_resource("ci://gco/index"))
        content = result.contents[0].content
        assert "ci://gco/config/CI.md" in content
        assert "ci://gco/config/SECURITY.md" in content
        assert "ci://gco/config/CODEOWNERS" in content
        # dependabot / release-notes automation appear when the files exist.
        if (run_mcp.GITHUB_DIR / "release.yml").is_file():
            assert "ci://gco/config/release.yml" in content

    def test_ci_workflow_file_resolves(self):
        """A real workflow must be readable through the resource URI."""
        result = asyncio.run(run_mcp.mcp.read_resource("ci://gco/workflows/unit-tests.yml"))
        content = result.contents[0].content
        # Sanity: content starts with a GitHub Actions workflow header.
        assert "on:" in content or "on :" in content
        assert "jobs:" in content

    def test_ci_workflow_missing_file_lists_alternatives(self):
        result = asyncio.run(run_mcp.mcp.read_resource("ci://gco/workflows/does-not-exist.yml"))
        content = result.contents[0].content
        assert "not found" in content
        assert "Available" in content
        # The available list should include at least one real workflow.
        assert "unit-tests.yml" in content

    def test_ci_composite_action_resolves_without_trailing_path(self):
        """Action URIs take the directory name only — handler appends action.yml."""
        result = asyncio.run(run_mcp.mcp.read_resource("ci://gco/actions/build-lambda-package"))
        content = result.contents[0].content
        # action.yml starts with a `name:` key.
        assert content.lstrip().startswith("name:") or "\nname:" in content

    def test_ci_config_file_allowlist_blocks_unlisted_names(self):
        """The config/ resolver is strictly allowlisted so it can't be coerced
        into reading arbitrary files via path traversal or typos."""
        result = asyncio.run(run_mcp.mcp.read_resource("ci://gco/config/not-in-allowlist.yml"))
        content = result.contents[0].content
        assert "not in the served allowlist" in content

    def test_ci_config_readme_reads(self):
        result = asyncio.run(run_mcp.mcp.read_resource("ci://gco/config/CI.md"))
        content = result.contents[0].content
        assert "# " in content  # Markdown heading

    def test_docs_index_cross_references_ci_group(self):
        """Discoverability: the docs index should point users at ci://gco/index."""
        result = asyncio.run(run_mcp.mcp.read_resource("docs://gco/index"))
        content = result.contents[0].content
        assert "ci://gco/index" in content


# =============================================================================
# Argv-translation tests for the read-only async tools.
#
# These tools all dispatch through ``asyncio.to_thread(cli_runner._run_cli,
# *args)``, so mocking ``cli_runner.subprocess.run`` works the same as for
# the existing sync-tool tests — the call still goes through ``_run_cli``
# down to ``subprocess.run``. Each class covers a minimal-args path and a
# full/all-flags path so we lock both branches of the optional-flag logic.
# =============================================================================


class TestStacksReadOnlyTools:
    """Argv translation for the read-only stacks inspection tools."""

    @pytest.mark.asyncio
    async def test_stack_diff_no_args(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.stack_diff()
            cmd = mock.call_args[0][0]
            assert os.path.basename(cmd[0]) == "gco"
            assert "stacks" in cmd
            assert "diff" in cmd
            # No stack name positional supplied.
            assert "gco-us-east-1" not in cmd

    @pytest.mark.asyncio
    async def test_stack_diff_with_stack_name(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.stack_diff(stack_name="gco-us-east-1")
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "diff" in cmd
            assert "gco-us-east-1" in cmd

    @pytest.mark.asyncio
    async def test_stack_outputs_required_args(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.stack_outputs(stack_name="gco-us-east-1", region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "outputs" in cmd
            assert "gco-us-east-1" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]

    @pytest.mark.asyncio
    async def test_stack_synth_default_is_quiet(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.stack_synth()
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "synth" in cmd
            assert "--quiet" in cmd
            # No stack name positional should be appended on the bare default call.
            assert "gco-us-east-1" not in cmd

    @pytest.mark.asyncio
    async def test_stack_synth_explicit_no_quiet_with_name(self):
        """quiet=False turns the CLI's default --quiet off; leaving the flag out kept it on."""
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.stack_synth(stack_name="gco-us-east-1", quiet=False)
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "synth" in cmd
            assert "gco-us-east-1" in cmd
            assert "--quiet" not in cmd
            assert cmd[-1] == "--no-quiet"

    @pytest.mark.asyncio
    async def test_valkey_status(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.valkey_status()
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "valkey" in cmd
            assert "status" in cmd

    @pytest.mark.asyncio
    async def test_aurora_status(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.aurora_status()
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "aurora" in cmd
            assert "status" in cmd


class TestStacksMutatingTools:
    """Argv translation for the cdk.json enable/disable toggles. Every tool
    must include ``-y`` since the underlying CLI commands prompt for
    confirmation and the MCP wrapper has to be non-interactive."""

    @pytest.mark.asyncio
    async def test_enable_fsx(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.enable_fsx()
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "fsx" in cmd
            assert "enable" in cmd
            assert "-y" in cmd

    @pytest.mark.asyncio
    async def test_disable_fsx(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.disable_fsx()
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "fsx" in cmd
            assert "disable" in cmd
            assert "-y" in cmd

    @pytest.mark.asyncio
    async def test_enable_valkey(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.enable_valkey()
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "valkey" in cmd
            assert "enable" in cmd
            assert "-y" in cmd

    @pytest.mark.asyncio
    async def test_disable_valkey(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.disable_valkey()
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "valkey" in cmd
            assert "disable" in cmd
            assert "-y" in cmd

    @pytest.mark.asyncio
    async def test_enable_aurora(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.enable_aurora()
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "aurora" in cmd
            assert "enable" in cmd
            assert "-y" in cmd

    @pytest.mark.asyncio
    async def test_disable_aurora(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.disable_aurora()
            cmd = mock.call_args[0][0]
            assert "stacks" in cmd
            assert "aurora" in cmd
            assert "disable" in cmd
            assert "-y" in cmd


class TestQueueTools:
    """Argv translation for the read-only queue tools."""

    @pytest.mark.asyncio
    async def test_queue_list_no_args(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.queue_list()
            cmd = mock.call_args[0][0]
            assert os.path.basename(cmd[0]) == "gco"
            assert "queue" in cmd
            assert "list" in cmd
            # The default limit=50 is always appended.
            assert "--limit" in cmd
            assert "50" in cmd
            # No region/namespace/status flags when those args were not supplied.
            assert "-r" not in cmd
            assert "-n" not in cmd
            assert "--status" not in cmd

    @pytest.mark.asyncio
    async def test_queue_list_full_args(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.queue_list(region="us-east-1", status="running", namespace="ns", limit=10)
            cmd = mock.call_args[0][0]
            assert "queue" in cmd
            assert "list" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            assert cmd[cmd.index("--status") : cmd.index("--status") + 2] == ["--status", "running"]
            assert cmd[cmd.index("-n") : cmd.index("-n") + 2] == ["-n", "ns"]
            assert cmd[cmd.index("--limit") : cmd.index("--limit") + 2] == ["--limit", "10"]
            assert "--cursor" not in cmd

    @pytest.mark.asyncio
    async def test_queue_list_reads_the_next_page_with_its_cursor(self):
        """`gco queue list --cursor` pages; the tool passes the cursor through."""
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.queue_list(status="running", cursor="eyJvZmZzZXQiOiA1MH0=")
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("--cursor") : cmd.index("--cursor") + 2] == [
                "--cursor",
                "eyJvZmZzZXQiOiA1MH0=",
            ]
            assert cmd[cmd.index("--status") : cmd.index("--status") + 2] == ["--status", "running"]

    @pytest.mark.asyncio
    async def test_queue_get_minimal(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.queue_get(job_id="abc")
            cmd = mock.call_args[0][0]
            assert "queue" in cmd
            assert "get" in cmd
            assert "abc" in cmd
            assert "-r" not in cmd

    @pytest.mark.asyncio
    async def test_queue_get_with_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.queue_get(job_id="abc", region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "queue" in cmd
            assert "get" in cmd
            assert "abc" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]

    @pytest.mark.asyncio
    async def test_queue_stats_no_args(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.queue_stats()
            cmd = mock.call_args[0][0]
            assert "queue" in cmd
            assert "stats" in cmd
            assert "-r" not in cmd

    @pytest.mark.asyncio
    async def test_queue_stats_with_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.queue_stats(region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "queue" in cmd
            assert "stats" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]

    @pytest.mark.asyncio
    async def test_queue_submit_minimal(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.queue_submit(manifest_path="job.yaml", region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "queue" in cmd
            assert "submit" in cmd
            assert "job.yaml" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            # No optional flags should leak in.
            assert "-n" not in cmd
            assert "--priority" not in cmd
            assert "--label" not in cmd

    @pytest.mark.asyncio
    async def test_queue_submit_full_args(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.queue_submit(
                manifest_path="job.yaml",
                region="us-east-1",
                namespace="ns",
                priority=42,
                labels={"team": "ml", "project": "training"},
            )
            cmd = mock.call_args[0][0]
            assert "queue" in cmd
            assert "submit" in cmd
            assert "job.yaml" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            assert cmd[cmd.index("-n") : cmd.index("-n") + 2] == ["-n", "ns"]
            assert cmd[cmd.index("--priority") : cmd.index("--priority") + 2] == [
                "--priority",
                "42",
            ]
            # Two label flags, one per dict entry, in insertion order.
            label_flag_count = sum(1 for arg in cmd if arg == "--label")
            assert label_flag_count == 2
            assert "team=ml" in cmd
            assert "project=training" in cmd


class TestTemplatesTools:
    """Argv translation for the read-only templates tools."""

    @pytest.mark.asyncio
    async def test_templates_list_no_args(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.templates_list()
            cmd = mock.call_args[0][0]
            assert "templates" in cmd
            assert "list" in cmd
            assert "-r" not in cmd

    @pytest.mark.asyncio
    async def test_templates_list_with_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.templates_list(region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "templates" in cmd
            assert "list" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]

    @pytest.mark.asyncio
    async def test_templates_get_minimal(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.templates_get(name="foo")
            cmd = mock.call_args[0][0]
            assert "templates" in cmd
            assert "get" in cmd
            assert "foo" in cmd
            assert "-r" not in cmd

    @pytest.mark.asyncio
    async def test_templates_get_with_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.templates_get(name="foo", region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "templates" in cmd
            assert "get" in cmd
            assert "foo" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]

    @pytest.mark.asyncio
    async def test_templates_create_minimal(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.templates_create(name="t1", manifest_path="job.yaml")
            cmd = mock.call_args[0][0]
            assert "templates" in cmd
            assert "create" in cmd
            # `gco templates create MANIFEST_PATH --name NAME`.
            assert cmd[cmd.index("create") + 1 :] == ["job.yaml", "--name", "t1"]
            assert "-r" not in cmd
            assert "-d" not in cmd

    @pytest.mark.asyncio
    async def test_templates_create_with_overrides(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.templates_create(
                name="t1",
                manifest_path="job.yaml",
                region="us-east-1",
                description="GPU training template",
            )
            cmd = mock.call_args[0][0]
            assert "templates" in cmd
            assert "create" in cmd
            assert cmd[cmd.index("create") + 1] == "job.yaml"
            assert cmd[cmd.index("--name") : cmd.index("--name") + 2] == ["--name", "t1"]
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            assert cmd[cmd.index("-d") : cmd.index("-d") + 2] == ["-d", "GPU training template"]

    @pytest.mark.asyncio
    async def test_templates_run_minimal(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.templates_run(template_name="t1", job_name="j1", region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "templates" in cmd
            assert "run" in cmd
            assert "t1" in cmd
            assert cmd[cmd.index("--name") : cmd.index("--name") + 2] == ["--name", "j1"]
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            assert "--namespace" not in cmd
            assert "-p" not in cmd
            assert "--priority" not in cmd

    @pytest.mark.asyncio
    async def test_templates_run_with_overrides(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.templates_run(
                template_name="t1",
                job_name="j1",
                region="us-east-1",
                namespace="ns2",
                params=["image=custom:v1"],
            )
            cmd = mock.call_args[0][0]
            assert "templates" in cmd
            assert "run" in cmd
            assert "t1" in cmd
            assert cmd[cmd.index("--name") : cmd.index("--name") + 2] == ["--name", "j1"]
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            assert cmd[cmd.index("--namespace") : cmd.index("--namespace") + 2] == [
                "--namespace",
                "ns2",
            ]
            assert cmd[cmd.index("-p") : cmd.index("-p") + 2] == ["-p", "image=custom:v1"]
            assert "--priority" not in cmd

    @pytest.mark.asyncio
    async def test_templates_run_auto_region_lets_the_cli_rank_the_regions(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.templates_run(
                template_name="t1", job_name="j1", auto_region=True, params=["gpus=4"]
            )
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("templates") :] == [
                "templates",
                "run",
                "t1",
                "--name",
                "j1",
                "--auto-region",
                "-p",
                "gpus=4",
            ]

    @pytest.mark.asyncio
    async def test_templates_run_needs_a_region_or_auto_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            result = await run_mcp.templates_run(template_name="t1", job_name="j1")
        assert json.loads(result) == {
            "error": (
                "Name the Region to run in with region, or set auto_region=True to have "
                "GCO pick the deployed Region that ranks highest on capacity"
            ),
            "code": "region_required",
            "parameter": "region",
        }
        mock.assert_not_called()


class TestWebhooksTools:
    """Argv translation for the read-only webhooks tools."""

    @pytest.mark.asyncio
    async def test_webhooks_list_no_args(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.webhooks_list()
            cmd = mock.call_args[0][0]
            assert "webhooks" in cmd
            assert "list" in cmd
            assert "-r" not in cmd

    @pytest.mark.asyncio
    async def test_webhooks_list_with_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.webhooks_list(region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "webhooks" in cmd
            assert "list" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]

    @pytest.mark.asyncio
    async def test_webhooks_get_minimal(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.webhooks_get(name="hook1")
            cmd = mock.call_args[0][0]
            assert "webhooks" in cmd
            assert "get" in cmd
            assert "hook1" in cmd
            assert "-r" not in cmd

    @pytest.mark.asyncio
    async def test_webhooks_get_with_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.webhooks_get(name="hook1", region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "webhooks" in cmd
            assert "get" in cmd
            assert "hook1" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]

    @pytest.mark.asyncio
    async def test_webhooks_create_basic(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.webhooks_create(
                url="https://example.com/hook",
                events=["job.completed"],
            )
            cmd = mock.call_args[0][0]
            assert "webhooks" in cmd
            assert "create" in cmd
            # The URL travels in the child's environment, not on argv.
            assert "--url" not in cmd
            assert "https://example.com/hook" not in cmd
            env = mock.call_args.kwargs["env"]
            assert env["GCO_WEBHOOK_URL"] == "https://example.com/hook"
            # One --event flag per entry.
            assert cmd.count("--event") == 1
            assert "job.completed" in cmd
            assert "-r" not in cmd
            assert "--secret" not in cmd

    @pytest.mark.asyncio
    async def test_webhooks_create_multiple_events(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.webhooks_create(
                url="https://example.com/hook",
                events=["job.started", "job.completed", "job.failed"],
                region="us-east-1",
                secret="my-secret",
            )
            cmd = mock.call_args[0][0]
            assert "webhooks" in cmd
            assert "create" in cmd
            # Three --event flags.
            assert cmd.count("--event") == 3
            assert "job.started" in cmd
            assert "job.completed" in cmd
            assert "job.failed" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            # The secret travels in the child's environment, not on argv.
            assert "--secret" not in cmd
            assert "my-secret" not in cmd
            assert mock.call_args.kwargs["env"]["GCO_WEBHOOK_SECRET"] == "my-secret"


class TestDagTools:
    """Argv translation for the read-only DAG tools."""

    @pytest.mark.asyncio
    async def test_dag_validate(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.dag_validate(manifest_path="dag.yaml")
            cmd = mock.call_args[0][0]
            assert "dag" in cmd
            assert "validate" in cmd
            assert "dag.yaml" in cmd

    @pytest.mark.asyncio
    async def test_dag_validate_with_full_path(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.dag_validate(manifest_path="examples/dags/sample.yaml")
            cmd = mock.call_args[0][0]
            assert "dag" in cmd
            assert "validate" in cmd
            assert "examples/dags/sample.yaml" in cmd

    @pytest.mark.asyncio
    async def test_dag_run(self):
        """A real run waits for every step, so it runs as a long task.

        Through the CLI runner it was killed by the two-minute timeout after
        its first steps were submitted.
        """
        long_task = AsyncMock(return_value='{"status": "ok", "task_id": "dag_run-1"}')
        with (
            patch("gco_mcp.tools.dag._run_long_task", long_task),
            patch("gco_mcp.cli_runner.subprocess.run") as run,
        ):
            result = await run_mcp.dag_run(
                manifest_path="dag.yaml", region="us-east-1", ctx=None, progress=None
            )
        assert json.loads(result)["task_id"] == "dag_run-1"
        run.assert_not_called()
        long_task.assert_awaited_once_with(
            ["gco", "dag", "run", "dag.yaml", "-r", "us-east-1"],
            ctx=None,
            progress=None,
            is_stack_op=False,
        )

    @pytest.mark.asyncio
    async def test_dag_run_dry_run(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.dag_run(manifest_path="dag.yaml", region="us-east-1", dry_run=True)
            cmd = mock.call_args[0][0]
            assert "dag" in cmd
            assert "run" in cmd
            assert "dag.yaml" in cmd
            assert "--dry-run" in cmd

    @pytest.mark.asyncio
    async def test_dag_run_auto_region_lets_the_cli_rank_the_regions(self):
        long_task = AsyncMock(return_value='{"status": "ok", "task_id": "dag_run-2"}')
        with patch("gco_mcp.tools.dag._run_long_task", long_task):
            await run_mcp.dag_run(
                manifest_path="dag.yaml", auto_region=True, ctx=None, progress=None
            )
        long_task.assert_awaited_once_with(
            ["gco", "dag", "run", "dag.yaml", "--auto-region"],
            ctx=None,
            progress=None,
            is_stack_op=False,
        )

    @pytest.mark.asyncio
    async def test_dag_run_passes_a_region_and_auto_region_for_the_cli_to_settle(self):
        """The CLI ignores --auto-region with --region; the tool does not decide that twice."""
        long_task = AsyncMock(return_value='{"status": "ok", "task_id": "dag_run-3"}')
        with patch("gco_mcp.tools.dag._run_long_task", long_task):
            await run_mcp.dag_run(
                manifest_path="dag.yaml",
                region="us-east-1",
                auto_region=True,
                ctx=None,
                progress=None,
            )
        assert long_task.await_args.args[0] == [
            "gco",
            "dag",
            "run",
            "dag.yaml",
            "-r",
            "us-east-1",
            "--auto-region",
        ]

    @pytest.mark.asyncio
    async def test_dag_run_needs_a_region_or_auto_region(self):
        """A run never falls back to the DAG file's region or the first deployed one."""
        long_task = AsyncMock()
        with (
            patch("gco_mcp.tools.dag._run_long_task", long_task),
            patch("gco_mcp.cli_runner.subprocess.run") as run,
        ):
            result = await run_mcp.dag_run(manifest_path="dag.yaml", ctx=None, progress=None)
        assert json.loads(result)["code"] == "region_required"
        long_task.assert_not_awaited()
        run.assert_not_called()

    @pytest.mark.asyncio
    async def test_dag_run_dry_run_needs_no_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.dag_run(manifest_path="dag.yaml", dry_run=True)
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("dag") :] == ["dag", "run", "dag.yaml", "--dry-run"]


class TestNodepoolsTools:
    """Argv translation for the read-only Karpenter nodepool tools."""

    @pytest.mark.asyncio
    async def test_nodepools_list_no_args(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.nodepools_list()
            cmd = mock.call_args[0][0]
            assert "nodepools" in cmd
            assert "list" in cmd
            assert "-r" not in cmd
            assert "--cluster" not in cmd

    @pytest.mark.asyncio
    async def test_nodepools_list_full_args(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.nodepools_list(region="us-east-1", cluster="my-cluster")
            cmd = mock.call_args[0][0]
            assert "nodepools" in cmd
            assert "list" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            assert cmd[cmd.index("--cluster") : cmd.index("--cluster") + 2] == [
                "--cluster",
                "my-cluster",
            ]

    @pytest.mark.asyncio
    async def test_nodepools_describe_minimal(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.nodepools_describe(nodepool_name="np1", region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "nodepools" in cmd
            assert "describe" in cmd
            assert "np1" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            assert "--cluster" not in cmd

    @pytest.mark.asyncio
    async def test_nodepools_describe_with_cluster(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.nodepools_describe(nodepool_name="np1", region="us-east-1", cluster="c1")
            cmd = mock.call_args[0][0]
            assert "nodepools" in cmd
            assert "describe" in cmd
            assert "np1" in cmd
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            assert cmd[cmd.index("--cluster") : cmd.index("--cluster") + 2] == ["--cluster", "c1"]

    @pytest.mark.asyncio
    async def test_nodepools_create_odcr_minimal(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.nodepools_create_odcr(
                name="gpu-reserved",
                region="us-east-1",
                capacity_reservation_id="cr-0123456789abcdef0",
                instance_type=["p4d.24xlarge"],
            )
            cmd = mock.call_args[0][0]
            assert "nodepools" in cmd
            assert "create-odcr" in cmd
            assert cmd[cmd.index("-n") : cmd.index("-n") + 2] == ["-n", "gpu-reserved"]
            assert cmd[cmd.index("-r") : cmd.index("-r") + 2] == ["-r", "us-east-1"]
            assert cmd[cmd.index("-c") : cmd.index("-c") + 2] == ["-c", "cr-0123456789abcdef0"]
            assert cmd[cmd.index("-i") : cmd.index("-i") + 2] == ["-i", "p4d.24xlarge"]
            assert cmd[cmd.index("--max-nodes") : cmd.index("--max-nodes") + 2] == [
                "--max-nodes",
                "100",
            ]
            # Optional flags absent when not supplied.
            assert "--fallback-on-demand" not in cmd
            assert "--efa" not in cmd
            assert "--cluster" not in cmd

    @pytest.mark.asyncio
    async def test_nodepools_create_odcr_with_options(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.nodepools_create_odcr(
                name="gpu-reserved",
                region="us-east-1",
                capacity_reservation_id="cr-0123456789abcdef0",
                instance_type=["p4d.24xlarge", "p5.48xlarge"],
                max_nodes=50,
                fallback_on_demand=True,
                efa=True,
                cluster="custom-cluster",
            )
            cmd = mock.call_args[0][0]
            assert "nodepools" in cmd
            assert "create-odcr" in cmd
            assert cmd[cmd.index("--max-nodes") : cmd.index("--max-nodes") + 2] == [
                "--max-nodes",
                "50",
            ]
            assert cmd.count("-i") == 2
            assert "p4d.24xlarge" in cmd
            assert "p5.48xlarge" in cmd
            assert "--fallback-on-demand" in cmd
            assert "--efa" in cmd
            assert cmd[cmd.index("--cluster") : cmd.index("--cluster") + 2] == [
                "--cluster",
                "custom-cluster",
            ]


class TestAnalyticsTools:
    """Argv translation for the read-only analytics tools."""

    @pytest.mark.asyncio
    async def test_analytics_doctor(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.analytics_doctor()
            cmd = mock.call_args[0][0]
            assert "analytics" in cmd
            assert "doctor" in cmd

    @pytest.mark.asyncio
    async def test_analytics_login_url(self):
        with (
            patch("gco_mcp.cli_runner.subprocess.run") as mock,
            patch.dict(os.environ, {"GCO_STUDIO_PASSWORD": "from-the-server-env"}),
        ):
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.analytics_login_url(username="alice")
            cmd = mock.call_args[0][0]
            assert "analytics" in cmd
            assert "studio" in cmd
            assert "login" in cmd
            assert cmd[cmd.index("--username") : cmd.index("--username") + 2] == [
                "--username",
                "alice",
            ]

    @pytest.mark.asyncio
    async def test_analytics_users_list(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.analytics_users_list()
            cmd = mock.call_args[0][0]
            assert "analytics" in cmd
            assert "users" in cmd
            assert "list" in cmd

    @pytest.mark.asyncio
    async def test_enable_analytics(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.enable_analytics()
            cmd = mock.call_args[0][0]
            assert "analytics" in cmd
            assert "enable" in cmd
            assert "-y" in cmd
            # It's the top-level `analytics enable`, not `stacks analytics enable`.
            assert "stacks" not in cmd

    @pytest.mark.asyncio
    async def test_disable_analytics(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.disable_analytics()
            cmd = mock.call_args[0][0]
            assert "analytics" in cmd
            assert "disable" in cmd
            assert "-y" in cmd
            assert "stacks" not in cmd

    @pytest.mark.asyncio
    async def test_analytics_user_add(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.analytics_user_add(username="alice", email="alice@example.com")
            cmd = mock.call_args[0][0]
            assert "analytics" in cmd
            assert "users" in cmd
            assert "add" in cmd
            assert cmd[cmd.index("--username") : cmd.index("--username") + 2] == [
                "--username",
                "alice",
            ]
            assert cmd[cmd.index("--email") : cmd.index("--email") + 2] == [
                "--email",
                "alice@example.com",
            ]
            # This CLI surface is interactive-friendly already — no -y flag.
            assert "-y" not in cmd


class TestConfigTools:
    """Argv translation for the read-only CLI config tools."""

    @pytest.mark.asyncio
    async def test_config_get_no_key(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            await run_mcp.config_get()
            cmd = mock.call_args[0][0]
            assert "config-cmd" in cmd
            assert "get" in cmd
            # When no key is supplied, the positional should be absent.
            assert "some.key" not in cmd

    @pytest.mark.asyncio
    async def test_config_get_with_key(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout='"value"', stderr="")
            await run_mcp.config_get(key="some.key")
            cmd = mock.call_args[0][0]
            assert "config-cmd" in cmd
            assert "get" in cmd
            assert "some.key" in cmd


class TestStorageReadOnlyTools:
    """Argv translation for the read-only storage tools."""

    @pytest.mark.asyncio
    async def test_files_get(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="contents", stderr="")
            await run_mcp.files_get(region="us-east-1")
            cmd = mock.call_args[0][0]
            assert "files" in cmd
            assert "get" in cmd
            # `files get REGION [-t type]` — region is positional, no -r.
            assert "us-east-1" in cmd
            assert "-r" not in cmd
            assert cmd[cmd.index("-t") : cmd.index("-t") + 2] == ["-t", "efs"]

    @pytest.mark.asyncio
    async def test_files_access_points_passes_file_system_and_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.files_access_points(
                file_system_id="fs-0123456789abcdef0", region="us-east-1"
            )
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("files") :] == [
                "files",
                "access-points",
                "fs-0123456789abcdef0",
                "-r",
                "us-east-1",
            ]


# =============================================================================
# Audit-decorator coverage on a representative async tool: success + error.
# These guard that the audit_logged wrapper still emits structured entries
# for the new async tools, both on the happy path and when the underlying
# CLI boundary raises.
# =============================================================================


class TestQueueToolsAuditCoverage:
    """End-to-end audit log coverage on an async read-only tool."""

    @pytest.mark.asyncio
    async def test_queue_list_success_audit_entry(self, caplog):
        with (
            caplog.at_level(logging.INFO, logger="gco.mcp.audit"),
            patch("gco_mcp.cli_runner.subprocess.run") as mock,
        ):
            mock.return_value = MagicMock(returncode=0, stdout="[]", stderr="")
            await run_mcp.queue_list()

        records = [r for r in caplog.records if r.name == "gco.mcp.audit"]
        invocations = [
            json.loads(r.message)
            for r in records
            if json.loads(r.message).get("event") == "mcp.tool.invocation"
        ]
        assert any(e["tool"] == "queue_list" and e["status"] == "success" for e in invocations)

    @pytest.mark.asyncio
    async def test_queue_list_error_audit_entry(self, caplog):
        with (
            caplog.at_level(logging.INFO, logger="gco.mcp.audit"),
            patch("gco_mcp.cli_runner._run_cli", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError),
        ):
            await run_mcp.queue_list()

        records = [r for r in caplog.records if r.name == "gco.mcp.audit"]
        invocations = [
            json.loads(r.message)
            for r in records
            if json.loads(r.message).get("event") == "mcp.tool.invocation"
        ]
        error_entries = [
            e for e in invocations if e["tool"] == "queue_list" and e["status"] == "error"
        ]
        assert error_entries
        assert "boom" in error_entries[-1]["error"]
