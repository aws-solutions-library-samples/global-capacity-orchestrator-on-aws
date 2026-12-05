"""
Tests for the inference and models CLI subgroups in cli/main.py.

Drives `gco inference deploy` with regions, env vars, labels, and
autoscaling flags, plus the models commands, through CliRunner
against a mocked InferenceManager and AWS client. An autouse fixture
patches cli.main.get_config so nothing tries to read a real cdk.json
during tests.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from cli.config import GCOConfig
from cli.main import cli


# Patch config loading for all tests with the concrete type Click passes to subcommands.
@pytest.fixture(autouse=True)
def mock_config():
    config = GCOConfig()
    with patch("cli.main.get_config", return_value=config):
        yield config


# =============================================================================
# inference deploy
# =============================================================================


class TestInferenceDeploy:
    def test_deploy_basic(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.deploy.return_value = {
            "endpoint_name": "my-ep",
            "target_regions": ["us-east-1"],
            "ingress_path": "/inference/my-ep",
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "deploy", "my-ep", "-i", "vllm/vllm:v1"])
        assert result.exit_code == 0
        assert "registered for deployment" in result.output

    @pytest.mark.parametrize("capacity_type", ["spot", "on-demand", "hyperpod"])
    def test_deploy_capacity_type_choices_reach_the_manager(self, runner, capacity_type):
        mock_mgr = MagicMock()
        mock_mgr.deploy.return_value = {
            "endpoint_name": "my-ep",
            "target_regions": ["us-east-1"],
            "ingress_path": "/inference/my-ep",
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "deploy", "my-ep", "-i", "img:v1", "--capacity-type", capacity_type],
            )
        assert result.exit_code == 0, result.output
        assert mock_mgr.deploy.call_args.kwargs["capacity_type"] == capacity_type

    def test_deploy_rejects_an_unknown_capacity_type(self, runner):
        result = runner.invoke(
            cli, ["inference", "deploy", "my-ep", "-i", "img:v1", "--capacity-type", "reserved"]
        )
        assert result.exit_code == 2
        assert "hyperpod" in result.output  # the choices are listed

    def test_documented_sglang_deploy_persists_runtime_contract(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.deploy.return_value = {
            "endpoint_name": "sglang-qwen",
            "target_regions": ["us-east-1"],
            "ingress_path": "/inference/sglang-qwen",
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                [
                    "inference",
                    "deploy",
                    "sglang-qwen",
                    "-i",
                    "lmsysorg/sglang:v0.5.23",
                    "--framework",
                    "sglang",
                    "--port",
                    "30000",
                    "-e",
                    "MODEL=Qwen/Qwen2.5-1.5B-Instruct",
                    "--extra-args=--model-path",
                    "--extra-args",
                    "Qwen/Qwen2.5-1.5B-Instruct",
                    "--extra-args=--revision",
                    "--extra-args",
                    "a" * 40,
                ],
            )
        assert result.exit_code == 0, result.output
        call_kwargs = mock_mgr.deploy.call_args.kwargs
        assert call_kwargs["framework"] == "sglang"
        assert call_kwargs["port"] == 30000
        assert call_kwargs["env"] == {"MODEL": "Qwen/Qwen2.5-1.5B-Instruct"}
        assert call_kwargs["extra_args"] == [
            "--model-path",
            "Qwen/Qwen2.5-1.5B-Instruct",
            "--revision",
            "a" * 40,
        ]

    @pytest.mark.parametrize("framework", ["tgi", "triton", "torchserve"])
    def test_only_vllm_and_sglang_are_framework_choices(self, runner, framework):
        """Only the two runtimes with a strict adapter contract are selectable."""
        mock_mgr = MagicMock()
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                [
                    "inference",
                    "deploy",
                    "ep",
                    "-i",
                    "registry.example/server:1",
                    "--framework",
                    framework,
                ],
            )
        assert result.exit_code == 2
        assert "Invalid value for '--framework'" in result.output
        assert "vllm" in result.output and "sglang" in result.output
        mock_mgr.deploy.assert_not_called()

    def test_deploy_with_regions(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.deploy.return_value = {
            "endpoint_name": "ep",
            "target_regions": ["us-east-1", "eu-west-1"],
            "ingress_path": "/inference/ep",
        }
        mock_client = MagicMock()
        mock_client.discover_regional_stacks.return_value = {
            "us-east-1": {},
            "eu-west-1": {},
        }
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                ["inference", "deploy", "ep", "-i", "img:v1", "-r", "us-east-1", "-r", "eu-west-1"],
            )
        assert result.exit_code == 0

    def test_deploy_with_env_and_labels(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.deploy.return_value = {
            "endpoint_name": "ep",
            "target_regions": ["us-east-1"],
            "ingress_path": "/inference/ep",
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                [
                    "inference",
                    "deploy",
                    "ep",
                    "-i",
                    "img:v1",
                    "-e",
                    "KEY=VAL",
                    "-l",
                    "team=ml",
                    "--min-replicas",
                    "1",
                    "--max-replicas",
                    "10",
                    "--autoscale-metric",
                    "cpu:70",
                ],
            )
        assert result.exit_code == 0
        call_kwargs = mock_mgr.deploy.call_args.kwargs
        assert call_kwargs["env"] == {"KEY": "VAL"}
        assert call_kwargs["labels"] == {"team": "ml"}
        assert call_kwargs["autoscaling"]["enabled"] is True

    def test_deploy_autoscale_metric_no_target(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.deploy.return_value = {
            "endpoint_name": "ep",
            "target_regions": ["us-east-1"],
            "ingress_path": "/inference/ep",
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "deploy", "ep", "-i", "img:v1", "--autoscale-metric", "memory"],
            )
        assert result.exit_code == 0
        call_kwargs = mock_mgr.deploy.call_args.kwargs
        assert call_kwargs["autoscaling"]["metrics"][0]["target"] == 70

    def test_deploy_warns_subset_regions(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.deploy.return_value = {
            "endpoint_name": "ep",
            "target_regions": ["us-east-1"],
            "ingress_path": "/inference/ep",
        }
        mock_client = MagicMock()
        mock_client.discover_regional_stacks.return_value = {
            "us-east-1": {},
            "eu-west-1": {},
        }
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli, ["inference", "deploy", "ep", "-i", "img:v1", "-r", "us-east-1"]
            )
        assert result.exit_code == 0
        assert "NOT deployed to" in result.output or "eu-west-1" in result.output

    def test_deploy_succeeds_when_the_region_comparison_lookup_fails(self, runner):
        """The endpoint is registered before the -r comparison; its failure is a warning."""
        mock_mgr = MagicMock()
        mock_mgr.deploy.return_value = {
            "endpoint_name": "ep",
            "target_regions": ["us-east-1"],
            "ingress_path": "/inference/ep",
        }
        mock_client = MagicMock()
        mock_client.discover_regional_stacks.side_effect = RuntimeError("DescribeRegions denied")
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli, ["inference", "deploy", "ep", "-i", "img:v1", "-r", "us-east-1"]
            )
        assert result.exit_code == 0, result.output
        assert "registered for deployment" in result.output
        assert "Could not list the other deployed Regions" in result.output
        assert "DescribeRegions denied" in result.output
        assert "Failed to deploy endpoint" not in result.output

    def test_deploy_value_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.deploy.side_effect = ValueError("No deployed regions")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "deploy", "ep", "-i", "img:v1"])
        assert result.exit_code != 0

    def test_deploy_generic_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.deploy.side_effect = RuntimeError("boom")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "deploy", "ep", "-i", "img:v1"])
        assert result.exit_code != 0

    def test_deploy_with_extra_args(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.deploy.return_value = {
            "endpoint_name": "ep",
            "target_regions": ["us-east-1"],
            "ingress_path": "/inference/ep",
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                [
                    "inference",
                    "deploy",
                    "ep",
                    "-i",
                    "vllm/vllm:v1",
                    "--extra-args",
                    "--kv-transfer-config",
                    "--extra-args",
                    '{"kv_connector":"P2pNcclConnector"}',
                ],
            )
        assert result.exit_code == 0
        call_kwargs = mock_mgr.deploy.call_args.kwargs
        assert call_kwargs["extra_args"] == [
            "--kv-transfer-config",
            '{"kv_connector":"P2pNcclConnector"}',
        ]

    def test_deploy_without_extra_args(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.deploy.return_value = {
            "endpoint_name": "ep",
            "target_regions": ["us-east-1"],
            "ingress_path": "/inference/ep",
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "deploy", "ep", "-i", "img:v1"])
        assert result.exit_code == 0
        call_kwargs = mock_mgr.deploy.call_args.kwargs
        assert call_kwargs["extra_args"] is None


# =============================================================================
# inference list
# =============================================================================


class TestInferenceList:
    def test_list_empty(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.list_endpoints.return_value = []
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "list"])
        assert result.exit_code == 0
        assert "No inference endpoints" in result.output

    def test_list_with_results(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.list_endpoints.return_value = [
            {
                "endpoint_name": "ep1",
                "desired_state": "running",
                "target_regions": ["us-east-1"],
                "spec": {"image": "img:v1", "replicas": 2},
            }
        ]
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "list"])
        assert result.exit_code == 0
        assert "ep1" in result.output
        assert "running" in result.output

    def test_list_with_filters(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.list_endpoints.return_value = []
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli, ["inference", "list", "--state", "running", "-r", "us-east-1"]
            )
        assert result.exit_code == 0

    def test_list_json_output(self, runner, mock_config):
        mock_mgr = MagicMock()
        mock_mgr.list_endpoints.return_value = [{"endpoint_name": "ep"}]
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["-o", "json", "inference", "list"])
        assert result.exit_code == 0

    def test_list_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.list_endpoints.side_effect = RuntimeError("fail")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "list"])
        assert result.exit_code != 0


# =============================================================================
# inference status
# =============================================================================


class TestInferenceStatus:
    def test_status_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "desired_state": "running",
            "spec": {"image": "img:v1", "replicas": 2, "gpu_count": 1, "port": 8000},
            "ingress_path": "/inference/ep",
            "namespace": "gco-inference",
            "created_at": "2025-01-01",
            "region_status": {
                "us-east-1": {
                    "state": "running",
                    "replicas_ready": 2,
                    "replicas_desired": 2,
                    "last_sync": "2025-01-01T00:00:00.000000+00:00",
                }
            },
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "status", "ep"])
        assert result.exit_code == 0
        assert "running" in result.output
        assert "us-east-1" in result.output

    def test_status_no_region_status(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "desired_state": "deploying",
            "spec": {"image": "img:v1"},
            "target_regions": ["us-east-1"],
            "region_status": {},
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "status", "ep"])
        assert result.exit_code == 0
        assert "Waiting for inference_monitor" in result.output

    def test_status_not_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "status", "ghost"])
        assert result.exit_code != 0

    def test_status_json_output(self, runner, mock_config):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = {"endpoint_name": "ep", "spec": {}}
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["-o", "json", "inference", "status", "ep"])
        assert result.exit_code == 0

    def test_status_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.side_effect = RuntimeError("fail")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "status", "ep"])
        assert result.exit_code != 0


# =============================================================================
# inference scale
# =============================================================================


class TestInferenceScale:
    def test_scale_success(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.scale.return_value = {"endpoint_name": "ep"}
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "scale", "ep", "-r", "4"])
        assert result.exit_code == 0
        assert "scaled to 4" in result.output

    def test_scale_not_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.scale.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "scale", "ep", "-r", "4"])
        assert result.exit_code != 0

    def test_scale_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.scale.side_effect = RuntimeError("fail")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "scale", "ep", "-r", "4"])
        assert result.exit_code != 0

    def test_scale_mooncake_error_guides_to_set_topology(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.scale.side_effect = ValueError(
            "Mooncake topology; use 'gco inference set-topology' instead"
        )
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "scale", "ep", "-r", "4"])
        assert result.exit_code != 0
        assert "gco inference set-topology" in result.output
        assert "scaled to 4" not in result.output


# =============================================================================
# inference stop
# =============================================================================


class TestInferenceStop:
    def test_stop_success(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.stop.return_value = {"desired_state": "stopped"}
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "stop", "ep", "-y"])
        assert result.exit_code == 0
        assert "marked for stop" in result.output

    def test_stop_not_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.stop.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "stop", "ep", "-y"])
        assert result.exit_code != 0

    def test_stop_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.stop.side_effect = RuntimeError("fail")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "stop", "ep", "-y"])
        assert result.exit_code != 0


# =============================================================================
# inference start
# =============================================================================


class TestInferenceStart:
    def test_start_success(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.start.return_value = {"desired_state": "running"}
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "start", "ep"])
        assert result.exit_code == 0
        assert "marked for start" in result.output

    def test_start_not_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.start.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "start", "ghost"])
        assert result.exit_code != 0
        assert "redeploy" in result.output
        assert "gco inference deploy" in result.output

    def test_start_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.start.side_effect = RuntimeError("fail")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "start", "ep"])
        assert result.exit_code != 0


# =============================================================================
# inference add-region / remove-region
# =============================================================================


def _region_client(*regions: str) -> MagicMock:
    client = MagicMock()
    client.discover_regional_stacks.return_value = {region: {} for region in regions}
    return client


class TestInferenceAddRegion:
    def _invoke(self, runner, mgr, client, *extra):
        with (
            patch("cli.inference.get_inference_manager", return_value=mgr),
            patch("cli.aws_client.get_aws_client", return_value=client),
        ):
            return runner.invoke(cli, [*extra, "inference", "add-region", "ep", "us-west-2"])

    def test_adds_a_deployed_region(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1"]}
        mgr.add_region.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        result = self._invoke(runner, mgr, _region_client("us-east-1", "us-west-2"))
        assert result.exit_code == 0, result.output
        mgr.add_region.assert_called_once_with("ep", "us-west-2")
        assert "now targets: us-east-1, us-west-2" in result.output
        assert "gco inference status ep" in result.output
        assert "NOT deployed" not in result.output

    def test_warns_about_deployed_regions_still_left_out(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1"]}
        mgr.add_region.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        client = _region_client("us-east-1", "us-west-2", "eu-west-1")
        result = self._invoke(runner, mgr, client)
        assert result.exit_code == 0, result.output
        assert "NOT deployed to: eu-west-1" in result.output
        assert "gco inference add-region" in result.output

    def test_machine_output_prints_the_updated_record(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1"]}
        mgr.add_region.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        result = self._invoke(runner, mgr, _region_client("us-east-1", "us-west-2"), "-o", "json")
        assert result.exit_code == 0, result.output
        assert '"us-west-2"' in result.output

    def test_an_already_targeted_region_is_a_no_op(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        client = _region_client("us-east-1", "us-west-2")
        result = self._invoke(runner, mgr, client)
        assert result.exit_code == 0, result.output
        assert "already targets us-west-2" in result.output
        mgr.add_region.assert_not_called()
        client.discover_regional_stacks.assert_not_called()

    def test_refuses_a_region_without_a_regional_stack(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1"]}
        result = self._invoke(runner, mgr, _region_client("us-east-1"))
        assert result.exit_code == 1
        assert "No GCO regional stack is deployed in us-west-2" in result.output
        assert "gco stacks regions add us-west-2 -y" in result.output
        mgr.add_region.assert_not_called()

    def test_unknown_endpoint(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = None
        result = self._invoke(runner, mgr, _region_client("us-east-1", "us-west-2"))
        assert result.exit_code == 1
        assert "Endpoint 'ep' not found" in result.output

    def test_endpoint_that_disappears_before_the_write(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1"]}
        mgr.add_region.return_value = None
        result = self._invoke(runner, mgr, _region_client("us-east-1", "us-west-2"))
        assert result.exit_code == 1
        assert "Endpoint 'ep' not found" in result.output

    def test_a_deleted_endpoint_reports_the_lifecycle_error(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1"]}
        mgr.add_region.side_effect = ValueError("Endpoint 'ep' is deleted")
        result = self._invoke(runner, mgr, _region_client("us-east-1", "us-west-2"))
        assert result.exit_code == 1
        assert "Endpoint 'ep' is deleted" in result.output

    def test_a_failed_region_lookup_is_reported(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1"]}
        client = MagicMock()
        client.discover_regional_stacks.side_effect = RuntimeError("throttled")
        result = self._invoke(runner, mgr, client)
        assert result.exit_code == 1
        assert "Failed to add us-west-2 to endpoint 'ep': throttled" in result.output

    def test_a_failed_write_reports_its_error_not_a_missing_endpoint(self, runner):
        """The manager turned a store failure into "not found"."""
        store = _region_store(["us-east-1"])
        result = self._invoke(
            runner, _real_manager(store), _region_client("us-east-1", "us-west-2")
        )
        assert result.exit_code == 1
        assert "Failed to add us-west-2 to endpoint 'ep': ProvisionedThroughputExceeded" in (
            result.output
        )
        assert "not found" not in result.output


def _region_store(target_regions: list[str]) -> MagicMock:
    """A store holding endpoint ``ep`` whose Region write fails."""
    store = MagicMock()
    store.get_endpoint.return_value = {
        "endpoint_name": "ep",
        "desired_state": "running",
        "lifecycle_id": "life-1",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "target_regions": list(target_regions),
        "cleanup_regions": list(target_regions),
    }
    store.update_target_regions.side_effect = RuntimeError("ProvisionedThroughputExceeded")
    return store


def _real_manager(store: MagicMock) -> Any:
    from cli.inference import InferenceManager

    manager = InferenceManager.__new__(InferenceManager)
    manager.config = MagicMock()
    manager._aws_client = MagicMock()
    manager._get_store = MagicMock(return_value=store)  # type: ignore[method-assign]
    return manager


class TestInferenceRemoveRegion:
    def _invoke(self, runner, mgr, client, *args, input=None):
        with (
            patch("cli.inference.get_inference_manager", return_value=mgr),
            patch("cli.aws_client.get_aws_client", return_value=client),
        ):
            return runner.invoke(cli, list(args), input=input)

    def _command(self, *extra):
        return ["inference", "remove-region", "ep", "us-west-2", *extra]

    def test_removes_a_region_and_warns_about_routing(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        mgr.remove_region.return_value = {"target_regions": ["us-east-1"]}
        client = _region_client("us-east-1", "us-west-2")
        result = self._invoke(runner, mgr, client, *self._command("-y"))
        assert result.exit_code == 0, result.output
        mgr.remove_region.assert_called_once_with("ep", "us-west-2")
        assert "now targets: us-east-1" in result.output
        assert "NOT deployed to: us-west-2" in result.output

    def test_confirmation_can_decline(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        client = _region_client("us-east-1", "us-west-2")
        result = self._invoke(runner, mgr, client, *self._command(), input="n\n")
        assert result.exit_code == 1
        assert "Aborted" in result.output
        assert "Failed to remove" not in result.output
        mgr.remove_region.assert_not_called()

    def test_confirmation_can_accept(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        mgr.remove_region.return_value = {"target_regions": ["us-east-1"]}
        client = _region_client("us-east-1")
        result = self._invoke(runner, mgr, client, *self._command(), input="y\n")
        assert result.exit_code == 0, result.output
        assert "Its resources in us-west-2 are deleted" in result.output
        mgr.remove_region.assert_called_once_with("ep", "us-west-2")

    def test_machine_output_prints_the_updated_record(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        mgr.remove_region.return_value = {"target_regions": ["us-east-1"], "endpoint_name": "ep"}
        client = _region_client("us-east-1")
        result = self._invoke(runner, mgr, client, "-o", "json", *self._command("-y"))
        assert result.exit_code == 0, result.output
        assert '"endpoint_name": "ep"' in result.output

    def test_a_region_the_endpoint_does_not_target_is_a_no_op(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1"]}
        result = self._invoke(runner, mgr, _region_client("us-east-1"), *self._command("-y"))
        assert result.exit_code == 0, result.output
        assert "does not target us-west-2" in result.output
        mgr.remove_region.assert_not_called()

    def test_refuses_to_remove_the_last_region(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-west-2"]}
        result = self._invoke(runner, mgr, _region_client("us-west-2"), *self._command("-y"))
        assert result.exit_code == 1
        assert "only Region" in result.output
        assert "gco inference stop ep" in result.output
        mgr.remove_region.assert_not_called()

    def test_unknown_endpoint(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = None
        result = self._invoke(runner, mgr, _region_client("us-east-1"), *self._command("-y"))
        assert result.exit_code == 1
        assert "Endpoint 'ep' not found" in result.output

    def test_endpoint_that_disappears_before_the_write(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        mgr.remove_region.return_value = None
        result = self._invoke(runner, mgr, _region_client("us-east-1"), *self._command("-y"))
        assert result.exit_code == 1
        assert "Endpoint 'ep' not found" in result.output

    def test_a_deleted_endpoint_reports_the_lifecycle_error(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        mgr.remove_region.side_effect = ValueError("Endpoint 'ep' is deleted")
        result = self._invoke(runner, mgr, _region_client("us-east-1"), *self._command("-y"))
        assert result.exit_code == 1
        assert "Endpoint 'ep' is deleted" in result.output

    def test_an_unexpected_failure_is_reported(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.side_effect = RuntimeError("table unavailable")
        result = self._invoke(runner, mgr, _region_client("us-east-1"), *self._command("-y"))
        assert result.exit_code == 1
        assert "Failed to remove us-west-2 from endpoint 'ep': table unavailable" in result.output

    def test_a_failed_region_lookup_after_removal_only_warns(self, runner):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = {"target_regions": ["us-east-1", "us-west-2"]}
        mgr.remove_region.return_value = {"target_regions": ["us-east-1"]}
        client = MagicMock()
        client.discover_regional_stacks.side_effect = RuntimeError("throttled")
        result = self._invoke(runner, mgr, client, *self._command("-y"))
        assert result.exit_code == 0, result.output
        assert "Could not list the deployed Regions (throttled)" in result.output

    def test_a_failed_write_reports_its_error_not_a_missing_endpoint(self, runner):
        """The manager turned a store failure into "not found"."""
        store = _region_store(["us-east-1", "us-west-2"])
        result = self._invoke(
            runner, _real_manager(store), _region_client("us-east-1"), *self._command("-y")
        )
        assert result.exit_code == 1
        assert (
            "Failed to remove us-west-2 from endpoint 'ep': ProvisionedThroughputExceeded"
            in result.output
        )
        assert "not found" not in result.output


# =============================================================================
# inference delete
# =============================================================================


class TestInferenceDelete:
    def test_delete_success(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.delete.return_value = {"desired_state": "deleted"}
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "delete", "ep", "-y"])
        assert result.exit_code == 0
        assert "marked for deletion" in result.output

    def test_delete_not_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.delete.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "delete", "ep", "-y"])
        assert result.exit_code != 0

    def test_delete_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.delete.side_effect = RuntimeError("fail")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "delete", "ep", "-y"])
        assert result.exit_code != 0


# =============================================================================
# inference update-image
# =============================================================================


class TestInferenceUpdateImage:
    def test_update_image_success(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.update_image.return_value = {"endpoint_name": "ep"}
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "update-image", "ep", "-i", "new:v2"])
        assert result.exit_code == 0
        assert "image updated" in result.output

    def test_update_image_not_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.update_image.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "update-image", "ep", "-i", "new:v2"])
        assert result.exit_code != 0

    def test_update_image_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.update_image.side_effect = RuntimeError("fail")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "update-image", "ep", "-i", "new:v2"])
        assert result.exit_code != 0


class TestSpecChangeOnStoppedEndpoint:
    """A stopped endpoint keeps a spec change until it is started."""

    NOTE = "Endpoint 'ep' is stopped; the change takes effect when it starts"
    CASES = [
        (["update-image", "ep", "-i", "new:v2"], "update_image", "Rolling update will be applied"),
        (
            ["set-topology", "ep", "--prefill", "2", "--decode", "2"],
            "set_topology",
            "adjust prefill",
        ),
        (
            ["configure-store", "ep", "--local-buffer-size", "2048"],
            "configure_store",
            "re-render the KV-cache",
        ),
        (["canary", "ep", "-i", "new:v2"], "canary_deploy", None),
        (["promote", "ep", "-y"], "promote_canary", None),
        (["rollback", "ep", "-y"], "rollback_canary", None),
    ]

    @staticmethod
    def _manager(method: str, desired_state: str) -> MagicMock:
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "spec": {"image": "img:v1", "canary": {"image": "new:v2", "weight": 10}},
        }
        getattr(mock_mgr, method).return_value = {
            "endpoint_name": "ep",
            "desired_state": desired_state,
            "spec": {"image": "new:v2"},
        }
        return mock_mgr

    @pytest.mark.parametrize(("args", "method", "rollout_message"), CASES)
    def test_a_stopped_endpoint_is_told_the_change_waits_for_start(
        self, runner, args, method, rollout_message
    ):
        with patch(
            "cli.inference.get_inference_manager", return_value=self._manager(method, "stopped")
        ):
            result = runner.invoke(cli, ["inference", *args])
        assert result.exit_code == 0, result.output
        assert self.NOTE in result.output
        assert "gco inference start ep" in result.output
        if rollout_message is not None:
            assert rollout_message not in result.output

    @pytest.mark.parametrize(("args", "method", "rollout_message"), CASES)
    def test_a_live_endpoint_gets_no_stopped_note(self, runner, args, method, rollout_message):
        with patch(
            "cli.inference.get_inference_manager", return_value=self._manager(method, "deploying")
        ):
            result = runner.invoke(cli, ["inference", *args])
        assert result.exit_code == 0, result.output
        assert self.NOTE not in result.output
        if rollout_message is not None:
            assert rollout_message in result.output


# =============================================================================
# models upload
# =============================================================================


class TestModelsUpload:
    def test_upload_success(self, runner, tmp_path):
        f = tmp_path / "model.bin"
        f.write_text("data")
        mock_mgr = MagicMock()
        mock_mgr.upload.return_value = {
            "files_uploaded": 1,
            "s3_uri": "s3://bucket/models/m",
        }
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["models", "upload", str(f), "-n", "my-model"])
        assert result.exit_code == 0
        assert "Uploaded 1 file" in result.output

    def test_upload_error(self, runner, tmp_path):
        f = tmp_path / "model.bin"
        f.write_text("data")
        mock_mgr = MagicMock()
        mock_mgr.upload.side_effect = RuntimeError("S3 error")
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["models", "upload", str(f), "-n", "my-model"])
        assert result.exit_code != 0


# =============================================================================
# models list
# =============================================================================


class TestModelsList:
    def test_list_empty(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.list_models.return_value = []
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["models", "list"])
        assert result.exit_code == 0
        assert "No models found" in result.output

    def test_list_with_results(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.list_models.return_value = [
            {
                "model_name": "llama3",
                "files": 5,
                "total_size_gb": 14.5,
                "s3_uri": "s3://bucket/models/llama3",
            }
        ]
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["models", "list"])
        assert result.exit_code == 0
        assert "llama3" in result.output

    def test_list_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.list_models.side_effect = RuntimeError("fail")
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["models", "list"])
        assert result.exit_code != 0


# =============================================================================
# models delete
# =============================================================================


class TestModelsDelete:
    def test_delete_success(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.delete_model.return_value = 5
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["models", "delete", "llama3", "-y"])
        assert result.exit_code == 0
        assert "Deleted 5 file" in result.output

    def test_delete_no_files(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.delete_model.return_value = 0
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["models", "delete", "empty", "-y"])
        assert result.exit_code == 0
        assert "No files found" in result.output

    @pytest.mark.parametrize("deleted", [5, 0])
    @pytest.mark.parametrize(
        ("output_format", "parse"), [("json", json.loads), ("yaml", yaml.safe_load)]
    )
    def test_delete_prints_one_document_with_the_count(self, runner, deleted, output_format, parse):
        """JSON/YAML mode printed {"status": "ok"} whether or not
        anything was deleted; the count is now the document."""
        mock_mgr = MagicMock()
        mock_mgr.delete_model.return_value = deleted
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["-o", output_format, "models", "delete", "llama3", "-y"])
        assert result.exit_code == 0, result.output
        assert parse(result.stdout) == {"model_name": "llama3", "files_deleted": deleted}
        assert ("No files found" in result.stderr) is (deleted == 0)

    def test_delete_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.delete_model.side_effect = RuntimeError("fail")
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["models", "delete", "m", "-y"])
        assert result.exit_code != 0


# =============================================================================
# models uri
# =============================================================================


class TestModelsUri:
    def test_uri_success(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_model_uri.return_value = "s3://bucket/models/llama3"
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["models", "uri", "llama3"])
        assert result.exit_code == 0
        assert result.stdout == "s3://bucket/models/llama3\n"

        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["--output", "json", "models", "uri", "llama3"])
        assert result.exit_code == 0
        assert json.loads(result.stdout) == {
            "model_name": "llama3",
            "s3_uri": "s3://bucket/models/llama3",
        }

    def test_uri_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_model_uri.side_effect = RuntimeError("fail")
        with patch("cli.models.get_model_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["models", "uri", "m"])
        assert result.exit_code != 0


# =============================================================================
# inference invoke
# =============================================================================


class TestInferenceInvoke:
    def _mock_endpoint(
        self,
        image="vllm/vllm-openai:v0.8.0",
        env=None,
        framework=None,
    ):
        spec = {"image": image, "env": env or {}}
        if framework is not None:
            spec["framework"] = framework
        return {
            "endpoint_name": "ep",
            "ingress_path": "/inference/ep",
            "spec": spec,
        }

    def test_invoke_with_prompt_vllm(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"choices": [{"text": "GPU orchestration is cool."}]}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "What is GPU?"])
        assert result.exit_code == 0
        assert "GPU orchestration is cool" in result.output

    def test_invoke_with_prompt_sglang_uses_native_generate_contract(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint(
            image="registry.example/team/private-server@sha256:" + "a" * 64,
            framework="sglang",
        )
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {
            "text": "SGLang response",
            "meta_info": {"finish_reason": {"type": "length"}, "completion_tokens": 3},
        }
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "Hello"])
        assert result.exit_code == 0, result.output
        assert "SGLang response" in result.output
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["path"] == "/inference/ep/generate"
        assert call_kwargs["stream"] is False
        assert call_kwargs["body"] == {
            "text": "Hello",
            "sampling_params": {"max_new_tokens": 100},
            "stream": False,
        }

    def test_invoke_sglang_is_inferred_from_the_official_image(self, runner):
        """Records written before ``framework`` existed still route by image name."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint(image="lmsysorg/sglang:v0.5.23")
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"text": "inferred", "meta_info": {}}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli, ["inference", "invoke", "ep", "-p", "Hello", "--max-tokens", "7"]
            )
        assert result.exit_code == 0, result.output
        assert "inferred" in result.output
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["path"] == "/inference/ep/generate"
        assert call_kwargs["body"]["sampling_params"] == {"max_new_tokens": 7}

    def test_invoke_sglang_explicit_openai_path_builds_openai_body(self, runner):
        """A caller-selected OpenAI path on an SGLang endpoint speaks OpenAI, not /generate."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint(
            image="lmsysorg/sglang:v0.5.23",
            env={"MODEL": "Qwen/Qwen2.5-1.5B-Instruct"},
            framework="sglang",
        )
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"choices": [{"text": "openai shape"}]}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                ["inference", "invoke", "ep", "-p", "Hello", "--path", "/v1/completions"],
            )
        assert result.exit_code == 0, result.output
        assert "openai shape" in result.output
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["path"] == "/inference/ep/v1/completions"
        assert call_kwargs["body"] == {
            "model": "Qwen/Qwen2.5-1.5B-Instruct",
            "prompt": "Hello",
            "max_tokens": 100,
            "stream": False,
        }

    def test_invoke_explicit_generate_path_on_any_endpoint_speaks_the_sglang_contract(self, runner):
        """``/generate`` is the only native generation path left; its body shape is SGLang's."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint(
            image="registry.example/team/private-server@sha256:" + "a" * 64,
        )
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"text": "native response", "meta_info": {}}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli, ["inference", "invoke", "ep", "-p", "Hello", "--path", "/generate"]
            )
        assert result.exit_code == 0, result.output
        assert "native response" in result.output
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["path"] == "/inference/ep/generate"
        assert call_kwargs["body"] == {
            "text": "Hello",
            "sampling_params": {"max_new_tokens": 100},
            "stream": False,
        }

    def test_invoke_persisted_tgi_record_is_treated_as_an_openai_server(self, runner):
        """The retired ``tgi`` contract is unknown now; such records fall back to OpenAI."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint(
            image="registry.example/team/private-server@sha256:" + "a" * 64,
            framework="tgi",
        )
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"choices": [{"text": "openai fallback"}]}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "Hello"])
        assert result.exit_code == 0, result.output
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["path"] == "/inference/ep/v1/completions"
        assert call_kwargs["body"]["prompt"] == "Hello"

    def test_invoke_with_raw_data(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"choices": [{"text": "raw response"}]}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                [
                    "inference",
                    "invoke",
                    "ep",
                    "-d",
                    '{"prompt": "Hi", "max_tokens": 10}',
                ],
            )
        assert result.exit_code == 0

    def test_invoke_with_explicit_path(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"result": "ok"}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                [
                    "inference",
                    "invoke",
                    "ep",
                    "-p",
                    "test",
                    "--path",
                    "/v1/chat/completions",
                ],
            )
        assert result.exit_code == 0
        call_args = mock_client.make_authenticated_request.call_args
        assert "/v1/chat/completions" in call_args.kwargs["path"]

    def test_invoke_no_prompt_or_data(self, runner):
        result = runner.invoke(cli, ["inference", "invoke", "ep"])
        assert result.exit_code != 0
        assert "Provide --prompt" in result.output

    def test_invoke_stream_flag_streams_openai_response(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock(ok=True, status_code=200, encoding="utf-8")
        mock_resp.iter_content.return_value = [b'data: {"token":"hel', b'lo"}\n\n']
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                ["inference", "invoke", "ep", "-p", "hello", "--stream"],
            )

        assert result.exit_code == 0
        assert 'data: {"token":"hello"}' in result.output
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["stream"] is True
        assert call_kwargs["body"]["stream"] is True
        mock_resp.close.assert_called_once_with()

    def test_invoke_raw_stream_true_auto_enables_transport(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock(ok=True, status_code=200, encoding="utf-8")
        mock_resp.iter_content.return_value = [b"data: first\n\n", b"data: second\n\n"]
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                [
                    "inference",
                    "invoke",
                    "ep",
                    "-d",
                    '{"prompt": "hello", "stream": true}',
                ],
            )

        assert result.exit_code == 0
        assert "data: first" in result.output
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["stream"] is True
        assert call_kwargs["body"]["stream"] is True
        mock_resp.close.assert_called_once_with()

    def test_invoke_no_stream_forces_raw_body_false(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock(ok=True, status_code=200)
        mock_resp.json.return_value = {"choices": [{"text": "buffered"}]}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                [
                    "inference",
                    "invoke",
                    "ep",
                    "-d",
                    '{"prompt": "hello", "stream": true}',
                    "--no-stream",
                ],
            )

        assert result.exit_code == 0
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["stream"] is False
        assert call_kwargs["body"]["stream"] is False

    def test_invoke_sglang_stream_keeps_generate_path_and_sets_body_flag(self, runner):
        """SGLang streams on the same native path; the request body carries the flag."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint(
            image="registry.example/team/private-server@sha256:" + "b" * 64,
            framework="sglang",
        )
        mock_client = MagicMock()
        mock_resp = MagicMock(ok=True, status_code=200, encoding="utf-8")
        mock_resp.headers = {"content-type": "text/event-stream; charset=utf-8"}
        mock_resp.iter_content.return_value = [
            b'data: {"text":"hel","meta_info":{}}\n\n',
            b'data: {"text":"hello","meta_info":{}}\n\ndata: [DONE]\n\n',
        ]
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                ["inference", "invoke", "ep", "-p", "hello", "--stream"],
            )

        assert result.exit_code == 0, result.output
        assert 'data: {"text":"hello","meta_info":{}}' in result.output
        assert "data: [DONE]" in result.output
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["path"] == "/inference/ep/generate"
        assert call_kwargs["stream"] is True
        assert call_kwargs["body"] == {
            "text": "hello",
            "sampling_params": {"max_new_tokens": 100},
            "stream": True,
        }

    def test_invoke_endpoint_not_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "invoke", "ghost", "-p", "hi"])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_invoke_http_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = False
        mock_resp.status_code = 502
        mock_resp.text = "Bad Gateway"
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hi"])
        assert result.exit_code != 0
        assert "502" in result.output

    def test_invoke_non_json_response(self, runner):
        import json

        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.side_effect = json.JSONDecodeError("not json", "", 0)
        mock_resp.text = "plain text response"
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hi"])
        assert result.exit_code == 0
        assert "plain text response" in result.output

    @pytest.mark.parametrize(
        "extra",
        [
            ["-p", "test"],
            ["-d", '{"inputs": []}'],
            ["-p", "test", "--path", "/v2/models/identity/infer"],
        ],
        ids=["prompt-only", "data-without-path", "path-without-data"],
    )
    def test_invoke_triton_without_a_model_path_and_tensors_explains_what_to_pass(
        self, runner, extra
    ):
        """Triton has no prompt API, so invoke refuses instead of POSTing a dead /v2/models."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint(
            image="nvcr.io/nvidia/tritonserver:25.01-py3"
        )
        mock_client = MagicMock()
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", *extra])
        assert result.exit_code == 1
        assert "/v2/models/<model>/infer" in result.output
        mock_client.make_authenticated_request.assert_not_called()

    def test_invoke_triton_posts_the_given_tensors_to_the_given_model(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint(
            image="nvcr.io/nvidia/tritonserver:25.01-py3"
        )
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"outputs": [{"name": "OUTPUT0", "data": [1, 2, 3]}]}
        mock_client.make_authenticated_request.return_value = mock_resp
        body = {"inputs": [{"name": "INPUT0", "shape": [3], "datatype": "FP32", "data": [1, 2, 3]}]}
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                [
                    "inference",
                    "invoke",
                    "ep",
                    "--path",
                    "/v2/models/identity/infer",
                    "-d",
                    json.dumps(body),
                ],
            )
        assert result.exit_code == 0, result.output
        call_args = mock_client.make_authenticated_request.call_args
        assert call_args.kwargs["path"] == "/inference/ep/v2/models/identity/infer"
        assert call_args.kwargs["body"] == body

    def test_invoke_prompt_on_a_kserve_v2_path_is_refused_for_any_image(self, runner):
        """A prompt can't become a v2 inference request even when the image isn't Triton's."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint(image="registry.example/kserve:1")
        mock_client = MagicMock()
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli, ["inference", "invoke", "ep", "-p", "hi", "--path", "/v2/models/m/infer"]
            )
        assert result.exit_code == 1
        assert "KServe v2 inference request" in result.output
        mock_client.make_authenticated_request.assert_not_called()

    def test_invoke_openai_message_format(self, runner):
        """Test extraction of chat completion message format."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"choices": [{"message": {"content": "Chat response here"}}]}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hi"])
        assert result.exit_code == 0
        assert "Chat response here" in result.output

    def test_invoke_exception(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.side_effect = RuntimeError("boom")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hi"])
        assert result.exit_code != 0
        assert "Failed to invoke" in result.output


class TestInferenceHealth:
    def _mock_endpoint(self, health_path="/health"):
        return {
            "endpoint_name": "ep",
            "ingress_path": "/inference/ep",
            "spec": {
                "image": "vllm/vllm-openai:v0.8.0",
                "health_check_path": health_path,
            },
        }

    def test_health_healthy(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = None
        mock_resp.text = ""
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "health", "ep"])
        assert result.exit_code == 0
        assert "healthy" in result.output

    def test_health_unhealthy(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = False
        mock_resp.status_code = 503
        mock_resp.json.side_effect = Exception("no json")
        mock_resp.text = "Service Unavailable"
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "health", "ep"])
        assert result.exit_code == 0
        assert "unhealthy" in result.output

    def test_health_endpoint_not_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "health", "nope"])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_health_with_region(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = None
        mock_resp.text = ""
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "health", "ep", "-r", "us-east-1"])
        assert result.exit_code == 0
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["target_region"] == "us-east-1"

    def test_health_custom_health_path(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint(health_path="/v2/health/ready")
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = None
        mock_resp.text = ""
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "health", "ep"])
        assert result.exit_code == 0
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert "/v2/health/ready" in call_kwargs["path"]

    def test_health_exception(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.side_effect = RuntimeError("boom")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "health", "ep"])
        assert result.exit_code != 0
        assert "Health check failed" in result.output

    @pytest.mark.parametrize("output_format", ["json", "yaml"])
    def test_health_machine_output(self, runner, mock_config, output_format):
        mock_config.output_format = output_format
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.status_code = 200
        mock_resp.json.return_value = None
        mock_resp.text = ""
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                ["-o", output_format, "inference", "health", "ep"],
            )
        assert result.exit_code == 0
        payload = (
            json.loads(result.stdout) if output_format == "json" else yaml.safe_load(result.stdout)
        )
        assert payload["endpoint"] == "ep"
        assert payload["status"] == "healthy"
        assert payload["http_status"] == 200
        assert payload["path"] == "/inference/ep/health"


class TestInferenceModels:
    def _mock_endpoint(self):
        return {
            "endpoint_name": "ep",
            "ingress_path": "/inference/ep",
            "spec": {"image": "vllm/vllm-openai:v0.8.0"},
        }

    def test_models_success(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {
            "object": "list",
            "data": [{"id": "facebook/opt-125m", "object": "model"}],
        }
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "models", "ep"])
        assert result.exit_code == 0
        assert "facebook/opt-125m" in result.output
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert "/v1/models" in call_kwargs["path"]

    def test_sglang_models_projects_server_info_identity_from_persisted_framework(self, runner):
        endpoint = self._mock_endpoint()
        endpoint["spec"]["image"] = "registry.example/team/private-server@sha256:" + "a" * 64
        endpoint["spec"]["framework"] = "sglang"
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = endpoint
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        # ``/server_info`` echoes every resolved launcher argument plus live
        # scheduler state; only the identity keys may reach the operator.
        mock_resp.json.return_value = {
            "model_path": "test/sglang-model",
            "served_model_name": "test/sglang-model",
            "tokenizer_path": "test/sglang-model",
            "revision": "a" * 40,
            "version": "0.5.19",
            "host": "0.0.0.0",
            "port": 30000,
            "mem_fraction_static": 0.88,
            "internal_states": [{"waiting_queue": 0, "memory_usage": {"weight": 1.0}}],
        }
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["-o", "json", "inference", "models", "ep"])
        assert result.exit_code == 0, result.output
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["method"] == "GET"
        assert call_kwargs["path"] == "/inference/ep/server_info"
        assert json.loads(result.stdout) == {
            "model_path": "test/sglang-model",
            "served_model_name": "test/sglang-model",
            "revision": "a" * 40,
            "tokenizer_path": "test/sglang-model",
            "version": "0.5.19",
        }

    def test_sglang_models_rejects_a_non_object_server_info_document(self, runner):
        endpoint = self._mock_endpoint()
        endpoint["spec"]["framework"] = "sglang"
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = endpoint
        mock_client = MagicMock()
        mock_resp = MagicMock(ok=True)
        mock_resp.json.return_value = ["not", "an", "object"]
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "models", "ep"])
        assert result.exit_code == 1
        assert "SGLang /server_info did not return a JSON object" in result.output

    def test_models_explicit_sglang_framework_overrides_a_vllm_record(self, runner):
        endpoint = self._mock_endpoint()
        endpoint["spec"]["framework"] = "vllm"
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = endpoint
        mock_client = MagicMock()
        mock_resp = MagicMock(ok=True)
        mock_resp.json.return_value = {"model_path": "m", "revision": "a" * 40}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "models", "ep", "--framework", "sglang"])
        assert result.exit_code == 0, result.output
        assert mock_client.make_authenticated_request.call_args.kwargs["path"] == (
            "/inference/ep/server_info"
        )

    def test_models_tgi_is_not_an_explicit_framework_choice(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "models", "ep", "--framework", "tgi"])
        assert result.exit_code == 2
        assert "Invalid value for '--framework'" in result.output

    def test_sglang_models_infers_the_official_image(self, runner):
        endpoint = self._mock_endpoint()
        endpoint["spec"]["image"] = "lmsysorg/sglang:v0.5.23"
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = endpoint
        mock_client = MagicMock()
        mock_resp = MagicMock(ok=True)
        mock_resp.json.return_value = {"model_path": "test/model", "revision": "a" * 40}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "models", "ep"])
        assert result.exit_code == 0, result.output
        assert mock_client.make_authenticated_request.call_args.kwargs["path"] == (
            "/inference/ep/server_info"
        )

    def test_models_on_triton_reads_the_statistics_inventory(self, runner):
        """Triton has no model list; /v2/models/stats names every loaded model and version."""
        endpoint = self._mock_endpoint()
        endpoint["spec"]["image"] = "nvcr.io/nvidia/tritonserver:26.09-py3"
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = endpoint
        mock_client = MagicMock()
        mock_resp = MagicMock(ok=True)
        stats = {"model_stats": [{"name": "identity", "version": "1"}]}
        mock_resp.json.return_value = stats
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "models", "ep"])
        assert result.exit_code == 0, result.output
        assert mock_client.make_authenticated_request.call_args.kwargs["path"] == (
            "/inference/ep/v2/models/stats"
        )
        assert '"identity"' in result.output

    @pytest.mark.parametrize("image", ["registry.example/openai-compatible:1"])
    def test_models_without_an_identity_document_fall_back_to_the_openai_inventory(
        self, runner, image
    ):
        endpoint = self._mock_endpoint()
        endpoint["spec"]["image"] = image
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = endpoint
        mock_client = MagicMock()
        mock_resp = MagicMock(ok=True)
        mock_resp.json.return_value = {"object": "list", "data": []}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "models", "ep"])
        assert result.exit_code == 0, result.output
        assert mock_client.make_authenticated_request.call_args.kwargs["path"] == (
            "/inference/ep/v1/models"
        )

    @pytest.mark.parametrize(
        ("persisted", "image", "expected"),
        [
            ("vllm", "lmsysorg/sglang:v0.5.23", "vllm"),
            ("sglang", "vllm/vllm-openai:v0.32.0", "sglang"),
            (None, "vllm/vllm-openai:v0.32.0", "vllm"),
            (None, "lmsysorg/sglang:v0.5.23", "sglang"),
            (None, "nvcr.io/nvidia/tritonserver:26.09-py3", "triton"),
            (None, "registry.example/team/private-server@sha256:" + "a" * 64, "openai"),
            # The retired TGI contract is no longer recognised from a record
            # or an image name; those endpoints are plain OpenAI-compatible
            # servers to the CLI until they are redeployed.
            ("tgi", "registry.example/team/private-server:1", "openai"),
            (None, "ghcr.io/huggingface/text-generation-inference:3.3.7", "openai"),
            ("custom", "lmsysorg/sglang:v0.5.23", "sglang"),
        ],
    )
    def test_resolve_invoke_framework_prefers_the_persisted_contract(
        self, persisted, image, expected
    ):
        from cli.commands.inference_cmd import _resolve_invoke_framework

        assert _resolve_invoke_framework(persisted, image.lower()) == expected

    def test_models_persisted_tgi_record_is_refused_as_unsupported(self, runner):
        """A record persisted under the retired ``tgi`` contract has no identity document."""
        endpoint = self._mock_endpoint()
        endpoint["spec"]["framework"] = "tgi"
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = endpoint
        mock_client = MagicMock()
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "models", "ep"])
        assert result.exit_code == 1
        assert "unsupported persisted inference framework" in result.output
        mock_client.make_authenticated_request.assert_not_called()

    def test_models_endpoint_not_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "models", "nope"])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_models_http_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = False
        mock_resp.status_code = 404
        mock_resp.text = "Not Found"
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "models", "ep"])
        assert result.exit_code != 0
        assert "HTTP 404" in result.output

    def test_models_with_region(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = {"object": "list", "data": []}
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "models", "ep", "-r", "eu-west-1"])
        assert result.exit_code == 0
        call_kwargs = mock_client.make_authenticated_request.call_args.kwargs
        assert call_kwargs["target_region"] == "eu-west-1"

    def test_models_non_json_response(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._mock_endpoint()
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.side_effect = __import__("json").JSONDecodeError("not json", "", 0)
        mock_resp.text = "plain text response"
        mock_client.make_authenticated_request.return_value = mock_resp
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "models", "ep"])
        assert result.exit_code == 0
        assert "plain text response" in result.output

    def test_models_exception(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.side_effect = RuntimeError("boom")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "models", "ep"])
        assert result.exit_code != 0
        assert "Failed to list models" in result.output


# =============================================================================
# Remaining inference command behavior
# =============================================================================


class TestInferenceInvokeRemaining:
    @staticmethod
    def _endpoint(image="vllm/vllm-openai:v0.8.0", **spec_updates):
        spec = {"image": image, "env": {}}
        spec.update(spec_updates)
        return {
            "endpoint_name": "ep",
            "ingress_path": "/inference/ep",
            "spec": spec,
        }

    @staticmethod
    def _buffered_response(payload):
        response = MagicMock()
        response.ok = True
        response.status_code = 200
        response.json.return_value = payload
        return response

    @staticmethod
    def _stream_response(chunks, content_type="text/event-stream; charset=utf-8"):
        response = MagicMock()
        response.ok = True
        response.status_code = 200
        response.headers = {"content-type": content_type}
        response.iter_content.return_value = chunks
        return response

    def _invoke_stream(self, runner, response):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint(env={"MODEL": "org/model"})
        mock_client = MagicMock()
        mock_client.make_authenticated_request.return_value = response
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                ["inference", "invoke", "ep", "--prompt", "hello", "--stream"],
            )
        return result, mock_client

    @pytest.mark.parametrize(
        ("raw_data", "expected_error"),
        [
            ("{not-json", "Failed to invoke endpoint"),
            ('["not", "an", "object"]', "--data must contain a JSON object"),
        ],
    )
    def test_invoke_rejects_invalid_raw_json(self, runner, raw_data, expected_error):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()
        mock_client = MagicMock()
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                ["inference", "invoke", "ep", "--data", raw_data],
            )

        assert result.exit_code != 0
        assert expected_error in result.output
        mock_client.make_authenticated_request.assert_not_called()

    @pytest.mark.parametrize(
        ("spec_updates", "expected_model"),
        [
            ({"env": {"MODEL": "org/env-model"}}, "org/env-model"),
            (
                {"args": ["--dtype", "auto", "--model", "org/argument-model"]},
                "org/argument-model",
            ),
            # The arguments name the served model ahead of the MODEL env, the
            # same precedence the renderer applies when it starts vLLM.
            (
                {"env": {"MODEL": "org/env-model"}, "args": ["--model=org/inline-model"]},
                "org/inline-model",
            ),
            (
                {"env": {"MODEL": "org/env-model"}, "args": ["org/positional-model"]},
                "org/positional-model",
            ),
            # --served-model-name is the name the API answers to.
            (
                {"env": {"MODEL": "org/env-model"}, "args": ["--served-model-name", "chat"]},
                "chat",
            ),
            ({"args": ["--served-model-name=chat", "--model", "org/m"]}, "chat"),
        ],
    )
    def test_invoke_selects_model_from_stored_spec(self, runner, spec_updates, expected_model):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint(**spec_updates)
        mock_client = MagicMock()
        mock_client.make_authenticated_request.return_value = self._buffered_response(
            {"choices": [{"text": "done"}]}
        )
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hello"])

        assert result.exit_code == 0
        assert mock_client.make_authenticated_request.call_count == 1
        request = mock_client.make_authenticated_request.call_args.kwargs
        assert request["body"]["model"] == expected_model

    @pytest.mark.parametrize(
        ("discovery_outcome", "expected_model"),
        [
            ("success", "org/discovered-model"),
            ("empty", "ep"),
            ("malformed", "ep"),
            ("failed", "ep"),
        ],
    )
    def test_invoke_vllm_model_discovery_falls_back_safely(
        self, runner, discovery_outcome, expected_model
    ):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()

        discovery_response = MagicMock()
        discovery_response.ok = discovery_outcome != "failed"
        discovery_response.status_code = 503 if discovery_outcome == "failed" else 200
        if discovery_outcome == "success":
            discovery_response.json.return_value = {"data": [{"id": "org/discovered-model"}]}
        elif discovery_outcome == "empty":
            discovery_response.json.return_value = {"data": []}
        elif discovery_outcome == "malformed":
            discovery_response.json.side_effect = __import__("json").JSONDecodeError(
                "malformed models response", "", 0
            )

        invoke_response = self._buffered_response({"choices": [{"text": "done"}]})
        mock_client = MagicMock()
        mock_client.make_authenticated_request.side_effect = [
            discovery_response,
            invoke_response,
        ]
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hello"])

        assert result.exit_code == 0
        discovery_request, invoke_request = mock_client.make_authenticated_request.call_args_list
        assert discovery_request.kwargs["method"] == "GET"
        assert discovery_request.kwargs["path"] == "/inference/ep/v1/models"
        assert invoke_request.kwargs["body"]["model"] == expected_model

    @pytest.mark.parametrize(
        "spec_updates",
        [
            # A --config file can name the model, so MODEL may not be served.
            {"env": {"MODEL": "org/env-model"}, "args": ["--config", "serve.yaml"]},
            {"env": {"MODEL": "org/env-model"}, "args": ["--config=serve.yaml"]},
            # A stored record with a null env still falls back to discovery.
            {"env": None},
        ],
    )
    def test_invoke_asks_vllm_when_the_spec_does_not_name_the_model(self, runner, spec_updates):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint(**spec_updates)
        discovery_response = self._buffered_response({"data": [{"id": "org/from-config"}]})
        invoke_response = self._buffered_response({"choices": [{"text": "done"}]})
        mock_client = MagicMock()
        mock_client.make_authenticated_request.side_effect = [discovery_response, invoke_response]
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hello"])

        assert result.exit_code == 0, result.output
        discovery_request, invoke_request = mock_client.make_authenticated_request.call_args_list
        assert discovery_request.kwargs["path"] == "/inference/ep/v1/models"
        assert invoke_request.kwargs["body"]["model"] == "org/from-config"

    def test_invoke_prompt_on_a_chat_path_sends_one_user_message(self, runner):
        """The chat API rejects a ``prompt`` body, so the prompt becomes one user turn."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint(env={"MODEL": "org/model"})
        mock_client = MagicMock()
        mock_client.make_authenticated_request.return_value = self._buffered_response(
            {"choices": [{"message": {"role": "assistant", "content": "hi there"}}]}
        )
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(
                cli,
                ["inference", "invoke", "ep", "-p", "hello", "--path", "/v1/chat/completions"],
            )

        assert result.exit_code == 0, result.output
        request = mock_client.make_authenticated_request.call_args.kwargs
        assert request["path"] == "/inference/ep/v1/chat/completions"
        assert request["body"] == {
            "model": "org/model",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 100,
            "stream": False,
        }
        assert "hi there" in result.output

    def test_invoke_non_vllm_server_ignores_vllm_only_argument_forms(self, runner):
        """A positional first argument or --config only names the model for vLLM."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint(
            image="example/custom-server:v1",
            env={"MODEL": "org/env-model"},
            args=["serve", "--config", "x.yaml"],
        )
        mock_client = MagicMock()
        mock_client.make_authenticated_request.return_value = self._buffered_response(
            {"choices": [{"text": "done"}]}
        )
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hello"])

        assert result.exit_code == 0, result.output
        assert mock_client.make_authenticated_request.call_count == 1
        request = mock_client.make_authenticated_request.call_args.kwargs
        assert request["body"]["model"] == "org/env-model"

    def test_invoke_unknown_image_uses_openai_fallback(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint(image="example/custom-server:v1")
        mock_client = MagicMock()
        mock_client.make_authenticated_request.return_value = self._buffered_response(
            {"choices": [{"text": "fallback"}]}
        )
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hello"])

        assert result.exit_code == 0
        assert mock_client.make_authenticated_request.call_count == 1
        request = mock_client.make_authenticated_request.call_args.kwargs
        assert request["path"] == "/inference/ep/v1/completions"
        assert request["body"]["model"] == "ep"

    @pytest.mark.parametrize(
        ("payload", "expected_output"),
        [
            # Shapes no adapter claims fall through to the structured document,
            # including the retired TGI ``generated_text`` forms.
            ({"generated_text": "dict result"}, '"generated_text": "dict result"'),
            ([{"generated_text": "list result"}], '"generated_text": "list result"'),
            ({"result": "unclaimed"}, '"result": "unclaimed"'),
        ],
    )
    def test_invoke_buffered_unclaimed_shapes_render_the_document(
        self, runner, payload, expected_output
    ):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint(image="registry.example/server:1")
        mock_client = MagicMock()
        mock_client.make_authenticated_request.return_value = self._buffered_response(payload)
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hello"])

        assert result.exit_code == 0, result.output
        assert expected_output in result.output

    @pytest.mark.parametrize(
        ("payload", "expected_output"),
        [
            ({"text": "native result", "meta_info": {}}, "native result"),
            # An empty ``text`` falls through to the structured rendering.
            ({"text": "", "meta_info": {}}, '"text": ""'),
            # A non-string ``text`` is not the SGLang contract; render the document.
            ({"text": ["a", "b"]}, '"text": ['),
        ],
    )
    def test_invoke_buffered_sglang_text_shapes(self, runner, payload, expected_output):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint(image="lmsysorg/sglang:v0.5.23")
        mock_client = MagicMock()
        mock_client.make_authenticated_request.return_value = self._buffered_response(payload)
        with (
            patch("cli.inference.get_inference_manager", return_value=mock_mgr),
            patch("cli.aws_client.get_aws_client", return_value=mock_client),
        ):
            result = runner.invoke(cli, ["inference", "invoke", "ep", "-p", "hello"])

        assert result.exit_code == 0, result.output
        assert expected_output in result.output

    def test_invoke_stream_http_error_closes_response(self, runner):
        response = MagicMock()
        response.ok = False
        response.status_code = 503
        response.text = "service unavailable"
        response.headers = {}

        result, _ = self._invoke_stream(runner, response)

        assert result.exit_code != 0
        assert "HTTP 503" in result.output
        response.close.assert_called_once_with()

    def test_invoke_stream_honors_explicit_charset(self, runner):
        response = self._stream_response(
            ["snowman: ☃".encode("utf-16-le")],
            content_type="text/event-stream; charset=utf-16-le",
        )

        result, _ = self._invoke_stream(runner, response)

        assert result.exit_code == 0
        assert "snowman: ☃" in result.output
        response.close.assert_called_once_with()

    def test_invoke_stream_invalid_charset_falls_back_to_utf8(self, runner):
        response = self._stream_response(
            ["café".encode()],
            content_type="text/event-stream; charset=not-a-real-charset",
        )

        result, _ = self._invoke_stream(runner, response)

        assert result.exit_code == 0
        assert "café" in result.output
        response.close.assert_called_once_with()

    def test_invoke_stream_accepts_str_and_skips_empty_chunks(self, runner):
        response = self._stream_response([b"", "", "first", b" second"])

        result, _ = self._invoke_stream(runner, response)

        assert result.exit_code == 0
        assert "first second" in result.output
        response.close.assert_called_once_with()

    def test_invoke_stream_decodes_split_multibyte_and_flushes_remainder(self, runner):
        response = self._stream_response([b"caf\xc3", b"\xa9 tail", b"\xe2\x82"])

        result, _ = self._invoke_stream(runner, response)

        assert result.exit_code == 0
        assert "café tail�" in result.output
        response.close.assert_called_once_with()

    def test_invoke_stream_iteration_error_closes_response(self, runner):
        response = self._stream_response([])
        response.iter_content.side_effect = RuntimeError("stream interrupted")

        result, _ = self._invoke_stream(runner, response)

        assert result.exit_code != 0
        assert "Failed to invoke endpoint: stream interrupted" in result.output
        response.close.assert_called_once_with()


class TestInferenceCanaryTransitions:
    CASES = [
        (
            "promote",
            "promote_canary",
            "Promoted: all traffic now serving canary:v2",
            "Promotion failed",
            "Failed to promote canary",
        ),
        (
            "rollback",
            "rollback_canary",
            "Rolled back: all traffic now serving primary:v1",
            "Rollback failed",
            "Failed to rollback canary",
        ),
    ]

    @staticmethod
    def _endpoint():
        return {
            "endpoint_name": "ep",
            "spec": {
                "image": "primary:v1",
                "canary": {"image": "canary:v2", "weight": 15},
            },
        }

    @pytest.mark.parametrize(
        ("command", "manager_method", "success_output", "false_output", "error_output"),
        CASES,
    )
    def test_transition_missing_endpoint(
        self,
        runner,
        command,
        manager_method,
        success_output,
        false_output,
        error_output,
    ):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", command, "ep", "--yes"])

        assert result.exit_code != 0
        assert "Endpoint 'ep' not found" in result.output
        getattr(mock_mgr, manager_method).assert_not_called()

    @pytest.mark.parametrize(
        ("command", "manager_method", "success_output", "false_output", "error_output"),
        CASES,
    )
    def test_transition_without_canary(
        self,
        runner,
        command,
        manager_method,
        success_output,
        false_output,
        error_output,
    ):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "spec": {"image": "primary:v1"},
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", command, "ep", "--yes"])

        assert result.exit_code != 0
        assert "has no active canary" in result.output
        getattr(mock_mgr, manager_method).assert_not_called()

    @pytest.mark.parametrize(
        ("command", "manager_method", "success_output", "false_output", "error_output"),
        CASES,
    )
    def test_transition_confirmation_cancelled(
        self,
        runner,
        command,
        manager_method,
        success_output,
        false_output,
        error_output,
    ):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", command, "ep"],
                input="n\n",
            )

        # Declining aborts like every other confirmation: a failure exit.
        assert result.exit_code == 1
        assert "Aborted" in result.output
        getattr(mock_mgr, manager_method).assert_not_called()

    @pytest.mark.parametrize(
        ("command", "manager_method", "success_output", "false_output", "error_output"),
        CASES,
    )
    def test_transition_success(
        self,
        runner,
        command,
        manager_method,
        success_output,
        false_output,
        error_output,
    ):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()
        getattr(mock_mgr, manager_method).return_value = {
            "spec": {"image": "canary:v2" if command == "promote" else "primary:v1"}
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", command, "ep", "--yes"])

        assert result.exit_code == 0
        assert success_output in result.output
        getattr(mock_mgr, manager_method).assert_called_once_with("ep")

    @pytest.mark.parametrize(
        ("command", "manager_method", "success_output", "false_output", "error_output"),
        CASES,
    )
    def test_transition_false_result(
        self,
        runner,
        command,
        manager_method,
        success_output,
        false_output,
        error_output,
    ):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()
        getattr(mock_mgr, manager_method).return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", command, "ep", "--yes"])

        assert result.exit_code != 0
        assert false_output in result.output

    @pytest.mark.parametrize(
        ("command", "manager_method", "success_output", "false_output", "error_output"),
        CASES,
    )
    def test_transition_value_error(
        self,
        runner,
        command,
        manager_method,
        success_output,
        false_output,
        error_output,
    ):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()
        getattr(mock_mgr, manager_method).side_effect = ValueError("invalid canary state")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", command, "ep", "--yes"])

        assert result.exit_code != 0
        assert "invalid canary state" in result.output
        assert error_output not in result.output

    @pytest.mark.parametrize(
        ("command", "manager_method", "success_output", "false_output", "error_output"),
        CASES,
    )
    def test_transition_generic_error(
        self,
        runner,
        command,
        manager_method,
        success_output,
        false_output,
        error_output,
    ):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()
        getattr(mock_mgr, manager_method).side_effect = RuntimeError("backend unavailable")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", command, "ep", "--yes"])

        assert result.exit_code != 0
        assert f"{error_output}: backend unavailable" in result.output


class TestInferenceSetTopology:
    def test_set_topology_success(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.set_topology.return_value = {
            "endpoint_name": "ep",
            "spec": {"mooncake": {"prefill_replicas": 3, "decode_replicas": 2}},
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "set-topology", "ep", "--prefill", "3", "--decode", "2"],
            )

        assert result.exit_code == 0
        assert "topology set to 3p2d" in result.output
        mock_mgr.set_topology.assert_called_once_with("ep", 3, 2)

    def test_set_topology_non_table_prints_result(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.set_topology.return_value = {
            "endpoint_name": "ep",
            "prefill_replicas": 4,
            "decode_replicas": 5,
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                [
                    "--output",
                    "json",
                    "inference",
                    "set-topology",
                    "ep",
                    "--prefill",
                    "4",
                    "--decode",
                    "5",
                ],
            )

        assert result.exit_code == 0
        assert '"prefill_replicas": 4' in result.output
        assert '"decode_replicas": 5' in result.output

    def test_set_topology_not_found(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.set_topology.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "set-topology", "ep", "--prefill", "1", "--decode", "1"],
            )

        assert result.exit_code != 0
        assert "Endpoint 'ep' not found" in result.output

    def test_set_topology_value_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.set_topology.side_effect = ValueError("prefill must be positive")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "set-topology", "ep", "--prefill", "1", "--decode", "1"],
            )

        assert result.exit_code != 0
        assert "prefill must be positive" in result.output
        assert "Failed to set topology" not in result.output

    def test_set_topology_generic_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.set_topology.side_effect = RuntimeError("write failed")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "set-topology", "ep", "--prefill", "1", "--decode", "1"],
            )

        assert result.exit_code != 0
        assert "Failed to set topology: write failed" in result.output


class TestInferenceConfigureStore:
    @staticmethod
    def _endpoint(store=None):
        return {
            "endpoint_name": "ep",
            "spec": {"mooncake": {"store": store or {}}},
        }

    @pytest.mark.parametrize(
        ("option_args", "expected_update"),
        [
            (["--enable-store"], {"enabled": True}),
            (["--disable-store"], {"enabled": False}),
            (["--no-cold-tier"], {"cold_tier_enabled": False}),
            (["--offload", "cpu"], {"offload": "cpu"}),
            (["--global-segment-size", "4096"], {"global_segment_size": 4096}),
            (["--local-buffer-size", "2048"], {"local_buffer_size": 2048}),
        ],
    )
    def test_configure_store_merges_each_option(self, runner, option_args, expected_update):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint({"preserved": "value"})
        mock_mgr.configure_store.return_value = {"endpoint_name": "ep"}
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "configure-store", "ep", *option_args],
            )

        assert result.exit_code == 0
        store_config = mock_mgr.configure_store.call_args.args[1]
        assert store_config["preserved"] == "value"
        for key, value in expected_update.items():
            assert store_config[key] == value

    def test_configure_store_cold_tier_enables_store(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint({"enabled": False, "offload": "disk"})
        mock_mgr.configure_store.return_value = {"endpoint_name": "ep"}
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "configure-store", "ep", "--cold-tier"],
            )

        assert result.exit_code == 0
        store_config = mock_mgr.configure_store.call_args.args[1]
        assert store_config == {
            "enabled": True,
            "offload": "disk",
            "cold_tier_enabled": True,
        }

    @pytest.mark.parametrize(
        ("option_args", "flags"),
        [
            (["--cold-tier"], ["--cold-tier"]),
            (["--no-cold-tier"], ["--no-cold-tier"]),
            (["--offload", "disk"], ["--offload"]),
            (["--cold-tier", "--offload", "cpu"], ["--cold-tier", "--offload"]),
        ],
    )
    def test_configure_store_deprecated_flags_warn_on_stderr_only(self, runner, option_args, flags):
        """Each deprecated flag is still applied, warns on stderr, and keeps JSON parseable."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint({"enabled": True})
        mock_mgr.configure_store.return_value = {
            "endpoint_name": "ep",
            "desired_state": "deploying",
        }
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli, ["-o", "json", "inference", "configure-store", "ep", *option_args]
            )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"endpoint_name": "ep", "desired_state": "deploying"}
        setting = {
            "--cold-tier": "store.cold_tier_enabled",
            "--no-cold-tier": "store.cold_tier_enabled",
            "--offload": "store.offload",
        }
        reason = {
            "--cold-tier": "the pods' Mooncake store has no S3 tier",
            "--no-cold-tier": "the pods' Mooncake store has no S3 tier",
            "--offload": "vLLM sets up the pods' Mooncake store without offload",
        }
        assert result.stderr == "".join(
            f"⚠ {flag} is deprecated and will be removed in the next major release: it is "
            f"recorded in the endpoint spec ({setting[flag]}) and has no effect on the pods, "
            f"because {reason[flag]}.\n"
            for flag in flags
        )

    @pytest.mark.parametrize(
        ("previous", "option_args", "rolls"),
        [
            ({"enabled": True}, ["--offload", "cpu"], False),
            ({"enabled": True}, ["--cold-tier"], False),
            ({"enabled": False}, ["--cold-tier"], True),
            ({"enabled": True}, ["--local-buffer-size", "2048"], True),
            (
                {"enabled": True, "global_segment_size": "4096"},
                ["--global-segment-size", "4096"],
                False,
            ),
            ({"enabled": True}, ["--disable-store"], True),
        ],
    )
    def test_configure_store_says_whether_the_role_pods_roll(
        self, runner, previous, option_args, rolls
    ):
        """Only the store's state and pool sizes reach mooncake.json and roll the pods."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint(previous)
        mock_mgr.configure_store.return_value = {"endpoint_name": "ep"}
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "configure-store", "ep", *option_args])
        assert result.exit_code == 0, result.output
        roll = "re-render the KV-cache store configuration in each region and roll the role pods"
        keep = "No setting the role pods read changed, so they keep running."
        assert (roll in result.stdout, keep in result.stdout) == (rolls, not rolls)

    def test_configure_store_rejects_no_settings(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "configure-store", "ep"])

        assert result.exit_code != 0
        assert "No store settings given" in result.output
        mock_mgr.configure_store.assert_not_called()

    def test_configure_store_without_settings_leaves_a_configured_store_alone(self, runner):
        """No flags re-wrote the current store block and redeployed."""
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint({"enabled": True, "offload": "cpu"})
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(cli, ["inference", "configure-store", "ep"])

        assert result.exit_code == 1
        assert "No store settings given" in result.output
        assert "nothing was changed" in result.output
        mock_mgr.configure_store.assert_not_called()
        mock_mgr.get_endpoint.assert_not_called()

    def test_configure_store_tolerates_malformed_stored_spec(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = {
            "endpoint_name": "ep",
            "spec": ["not", "a", "mapping"],
        }
        mock_mgr.configure_store.return_value = {"endpoint_name": "ep"}
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "configure-store", "ep", "--offload", "disk"],
            )

        assert result.exit_code == 0
        mock_mgr.configure_store.assert_called_once_with("ep", {"offload": "disk"})

    def test_configure_store_missing_endpoint(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "configure-store", "ep", "--enable-store"],
            )

        assert result.exit_code != 0
        assert "Endpoint 'ep' not found" in result.output
        mock_mgr.configure_store.assert_not_called()

    def test_configure_store_false_result(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()
        mock_mgr.configure_store.return_value = None
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "configure-store", "ep", "--enable-store"],
            )

        assert result.exit_code != 0
        assert "Endpoint 'ep' not found" in result.output

    def test_configure_store_value_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()
        mock_mgr.configure_store.side_effect = ValueError("invalid store size")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "configure-store", "ep", "--enable-store"],
            )

        assert result.exit_code != 0
        assert "invalid store size" in result.output
        assert "Failed to configure store" not in result.output

    def test_configure_store_generic_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.get_endpoint.return_value = self._endpoint()
        mock_mgr.configure_store.side_effect = RuntimeError("database unavailable")
        with patch("cli.inference.get_inference_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                ["inference", "configure-store", "ep", "--enable-store"],
            )

        assert result.exit_code != 0
        assert "Failed to configure store: database unavailable" in result.output


class TestInferencePopulateKv:
    def test_populate_kv_non_table_prints_result(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.populate_kv_cache.return_value = {
            "files_uploaded": 3,
            "s3_uri": "s3://region-bucket/mooncake-kv/ep/",
        }
        with patch("cli.models.get_regional_bucket_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                [
                    "--output",
                    "json",
                    "inference",
                    "populate-kv",
                    "ep",
                    "./warm-cache",
                    "--region",
                    "us-west-2",
                ],
            )

        assert result.exit_code == 0
        # stdout is exactly the upload result; the deprecation goes to stderr.
        assert json.loads(result.stdout) == {
            "files_uploaded": 3,
            "s3_uri": "s3://region-bucket/mooncake-kv/ep/",
        }
        assert "gco inference populate-kv is deprecated" in result.stderr
        mock_mgr.populate_kv_cache.assert_called_once_with("./warm-cache", "us-west-2", "ep")

    def test_populate_kv_error(self, runner):
        mock_mgr = MagicMock()
        mock_mgr.populate_kv_cache.side_effect = RuntimeError("upload failed")
        with patch("cli.models.get_regional_bucket_manager", return_value=mock_mgr):
            result = runner.invoke(
                cli,
                [
                    "inference",
                    "populate-kv",
                    "ep",
                    "./warm-cache",
                    "--region",
                    "us-west-2",
                ],
            )

        assert result.exit_code != 0
        assert "Failed to populate KV cache: upload failed" in result.output


# =============================================================================
# inference invoke: naming the served model on a model-not-found 404
# =============================================================================


_REQUESTED = "Qwen/Qwen2.5-1.5B-Instruct"
_SERVED = "Qwen/Qwen3-0.6B"
_VLLM_404 = json.dumps(
    {
        "error": {
            "message": f"The model `{_REQUESTED}` does not exist.",
            "type": "NotFoundError",
            "param": "model",
            "code": 404,
        }
    }
)


class TestInvokeServedModelHint:
    """A vLLM 404 for the requested model names the model the endpoint serves."""

    @staticmethod
    def _endpoint(image="vllm/vllm-openai:v0.32.0", env=None, args=None, framework=None):
        spec = {"image": image, "env": {"MODEL": _REQUESTED} if env is None else env}
        if args is not None:
            spec["args"] = args
        if framework is not None:
            spec["framework"] = framework
        return {"endpoint_name": "ep", "ingress_path": "/inference/ep", "spec": spec}

    @staticmethod
    def _client(*, post_status=404, post_text=_VLLM_404, models=None, models_ok=True):
        client = MagicMock()
        post = MagicMock(ok=post_status < 400, status_code=post_status, text=post_text)
        models_resp = MagicMock(ok=models_ok)
        models_resp.json.return_value = {
            "data": [{"id": model} for model in ([_SERVED] if models is None else models)]
        }

        def request(*, method, path, **_kwargs):
            if method == "GET":
                assert path == "/inference/ep/v1/models"
                return models_resp
            return post

        client.make_authenticated_request.side_effect = request
        return client

    @staticmethod
    def _invoke(runner, endpoint, client, *extra):
        manager = MagicMock()
        manager.get_endpoint.return_value = endpoint
        with (
            patch("cli.inference.get_inference_manager", return_value=manager),
            patch("cli.aws_client.get_aws_client", return_value=client),
        ):
            return runner.invoke(cli, ["inference", "invoke", "ep", *extra])

    @staticmethod
    def _get_calls(client):
        return [
            call
            for call in client.make_authenticated_request.call_args_list
            if call.kwargs["method"] == "GET"
        ]

    def test_names_the_served_model_and_the_model_env_cause(self, runner):
        client = self._client()
        result = self._invoke(runner, self._endpoint(), client, "-p", "hi")

        assert result.exit_code == 1
        assert "HTTP 404" in result.output
        assert f"ep serves {_SERVED}, not {_REQUESTED}." in result.output
        assert "vLLM does not read MODEL" in result.output
        assert "before v8.12.0" in result.output
        assert "Invoke Says the Model Does Not Exist" in result.output
        assert f'-d \'{{"model": "{_SERVED}", "prompt": "Hello", "max_tokens": 50}}\'' in (
            result.output
        )

    def test_a_pinned_region_is_asked_and_kept_in_the_example(self, runner):
        client = self._client()
        result = self._invoke(runner, self._endpoint(), client, "-p", "hi", "-r", "us-west-2")

        assert result.exit_code == 1
        assert "gco inference invoke ep -r us-west-2 -d" in result.output
        assert self._get_calls(client)[0].kwargs["target_region"] == "us-west-2"

    def test_a_streamed_request_gets_the_same_hint(self, runner):
        client = self._client()
        result = self._invoke(runner, self._endpoint(), client, "-p", "hi", "--stream")

        assert result.exit_code == 1
        assert f"ep serves {_SERVED}" in result.output

    def test_raw_data_naming_another_model_gets_the_served_model_only(self, runner):
        client = self._client()
        body = json.dumps({"model": "my/other-model", "prompt": "hi"})
        result = self._invoke(runner, self._endpoint(), client, "-d", body)

        assert result.exit_code == 1
        assert f"ep serves {_SERVED}, not my/other-model." in result.output
        assert "vLLM does not read MODEL" not in result.output

    def test_a_model_named_in_the_args_is_not_blamed_on_model_env(self, runner):
        client = self._client()
        endpoint = self._endpoint(env={}, args=["--model", _REQUESTED])
        result = self._invoke(runner, endpoint, client, "-p", "hi")

        assert result.exit_code == 1
        assert f"ep serves {_SERVED}, not {_REQUESTED}." in result.output
        assert "vLLM does not read MODEL" not in result.output

    def test_no_hint_when_the_requested_model_is_served(self, runner):
        client = self._client(models=[_REQUESTED])
        result = self._invoke(runner, self._endpoint(), client, "-p", "hi")

        assert result.exit_code == 1
        assert "HTTP 404" in result.output
        assert "serves" not in result.output

    @pytest.mark.parametrize(
        ("models", "models_ok"),
        [([], True), ([_SERVED], False)],
        ids=["empty-inventory", "inventory-error-status"],
    )
    def test_no_hint_without_a_usable_inventory(self, runner, models, models_ok):
        client = self._client(models=models, models_ok=models_ok)
        result = self._invoke(runner, self._endpoint(), client, "-p", "hi")

        assert result.exit_code == 1
        assert "serves" not in result.output

    def test_no_hint_when_the_inventory_request_fails(self, runner):
        client = self._client()
        post = MagicMock(ok=False, status_code=404, text=_VLLM_404)

        def request(*, method, **_kwargs):
            if method == "GET":
                raise RuntimeError("connection reset")
            return post

        client.make_authenticated_request.side_effect = request
        result = self._invoke(runner, self._endpoint(), client, "-p", "hi")

        assert result.exit_code == 1
        assert "HTTP 404" in result.output
        assert "serves" not in result.output

    def test_other_errors_do_not_query_the_inventory(self, runner):
        client = self._client(post_status=502, post_text="Bad Gateway")
        result = self._invoke(runner, self._endpoint(), client, "-p", "hi")

        assert result.exit_code == 1
        assert "HTTP 502" in result.output
        assert self._get_calls(client) == []

    def test_sglang_requests_carry_no_model_to_check(self, runner):
        client = self._client()
        endpoint = self._endpoint(image="lmsysorg/sglang:v0.5.23", framework="sglang")
        result = self._invoke(runner, endpoint, client, "-p", "hi")

        assert result.exit_code == 1
        assert self._get_calls(client) == []


class TestModelNamedOnlyByEnv:
    """The MODEL-env cause is claimed only when nothing else names the model."""

    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            ({"env": {"MODEL": _REQUESTED}}, True),
            ({"env": {"MODEL": _REQUESTED}, "args": ["--max-model-len", "4096"]}, True),
            ({"env": {"MODEL": "other"}}, False),
            ({"env": {}}, False),
            ("not-a-spec", False),
            ({"env": {"MODEL": _REQUESTED}, "args": [_REQUESTED]}, False),
            ({"env": {"MODEL": _REQUESTED}, "args": ["--model", _REQUESTED]}, False),
            ({"env": {"MODEL": _REQUESTED}, "args": [f"--served-model-name={_REQUESTED}"]}, False),
        ],
    )
    def test_cases(self, spec, expected):
        from cli.commands.inference_cmd import _model_named_only_by_env

        assert _model_named_only_by_env(spec, _REQUESTED) is expected


# =============================================================================
# Machine-readable results of the mutation commands
# =============================================================================

_CANARY_ENDPOINT = {
    "endpoint_name": "ep",
    "desired_state": "running",
    "spec": {"image": "img:v1", "canary": {"image": "img:v2", "weight": 10, "replicas": 1}},
}

#: (arguments after ``inference``, the manager method that returns the record)
_MUTATIONS = [
    (["scale", "ep", "--replicas", "3"], "scale"),
    (["stop", "ep", "-y"], "stop"),
    (["start", "ep"], "start"),
    (["delete", "ep", "-y"], "delete"),
    (["update-image", "ep", "-i", "img:v2"], "update_image"),
    (["canary", "ep", "-i", "img:v2"], "canary_deploy"),
    (["promote", "ep", "-y"], "promote_canary"),
    (["rollback", "ep", "-y"], "rollback_canary"),
]


class TestMutationResults:
    @pytest.mark.parametrize("output", ["json", "yaml"])
    @pytest.mark.parametrize(("args", "method"), _MUTATIONS, ids=[a[0] for a, _m in _MUTATIONS])
    def test_machine_output_is_the_updated_record(self, runner, args, method, output):
        record = {"endpoint_name": "ep", "desired_state": "running", "spec": {"image": "img:v2"}}
        mgr = MagicMock()
        mgr.get_endpoint.return_value = _CANARY_ENDPOINT
        getattr(mgr, method).return_value = record
        with patch("cli.inference.get_inference_manager", return_value=mgr):
            result = runner.invoke(cli, ["-o", output, "inference", *args])
        assert result.exit_code == 0, result.output
        loads = json.loads if output == "json" else yaml.safe_load
        assert loads(result.output) == record

    @pytest.mark.parametrize(("args", "method"), _MUTATIONS, ids=[a[0] for a, _m in _MUTATIONS])
    def test_table_output_prints_no_record(self, runner, args, method):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = _CANARY_ENDPOINT
        getattr(mgr, method).return_value = {"endpoint_name": "ep", "spec": {"image": "img:v2"}}
        with patch("cli.inference.get_inference_manager", return_value=mgr):
            result = runner.invoke(cli, ["inference", *args])
        assert result.exit_code == 0, result.output
        assert "endpoint_name" not in result.output

    @pytest.mark.parametrize(
        ("command", "method"), [("promote", "promote_canary"), ("rollback", "rollback_canary")]
    )
    def test_a_declined_confirmation_aborts_with_a_failure(self, runner, command, method):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = _CANARY_ENDPOINT
        with patch("cli.inference.get_inference_manager", return_value=mgr):
            result = runner.invoke(cli, ["inference", command, "ep"], input="n\n")
        assert result.exit_code == 1, result.output
        assert "Aborted" in result.output
        assert "Cancelled" not in result.output
        assert "Failed to" not in result.output
        getattr(mgr, method).assert_not_called()

    @pytest.mark.parametrize(
        ("command", "method"), [("promote", "promote_canary"), ("rollback", "rollback_canary")]
    )
    def test_an_accepted_confirmation_proceeds(self, runner, command, method):
        mgr = MagicMock()
        mgr.get_endpoint.return_value = _CANARY_ENDPOINT
        getattr(mgr, method).return_value = {"spec": {"image": "img:v2"}}
        with patch("cli.inference.get_inference_manager", return_value=mgr):
            result = runner.invoke(cli, ["inference", command, "ep"], input="y\n")
        assert result.exit_code == 0, result.output
        getattr(mgr, method).assert_called_once_with("ep")


# =============================================================================
# deploy option validation
# =============================================================================


class TestDeployOptionValidation:
    def _deploy(self, runner, *extra):
        mgr = MagicMock()
        mgr.deploy.return_value = {
            "endpoint_name": "ep",
            "target_regions": ["us-east-1"],
            "ingress_path": "/inference/ep",
        }
        with patch("cli.inference.get_inference_manager", return_value=mgr):
            result = runner.invoke(cli, ["inference", "deploy", "ep", "-i", "img:v1", *extra])
        return result, mgr

    @pytest.mark.parametrize(
        ("extra", "option", "fragment"),
        [
            (["--autoscale-metric", "cpu:70%"], "'--autoscale-metric'", "'cpu:70%'"),
            (["--autoscale-metric", "cpu:"], "'--autoscale-metric'", "'cpu:'"),
            (["--autoscale-metric", "cpu:0"], "'--autoscale-metric'", "'cpu:0'"),
            (["--autoscale-metric", "qps:10"], "'--autoscale-metric'", "gpu_memory"),
            (["-e", "MODEL"], "'--env' / '-e'", "'MODEL'"),
            (["-e", "=value"], "'--env' / '-e'", "'=value'"),
            (["-l", "team"], "'--label' / '-l'", "'team'"),
            (["--node-selector", "inf2"], "'--node-selector'", "'inf2'"),
            (["--min-replicas", "0", "--autoscale-metric", "cpu"], "'--min-replicas'", "0"),
            (["--max-replicas", "0", "--autoscale-metric", "cpu"], "'--max-replicas'", "0"),
        ],
        ids=[
            "percent-sign",
            "empty-target",
            "zero-target",
            "unknown-metric",
            "env-without-value",
            "env-without-key",
            "label-without-value",
            "selector-without-value",
            "zero-min",
            "zero-max",
        ],
    )
    def test_a_malformed_value_is_a_usage_error(self, runner, extra, option, fragment):
        result, mgr = self._deploy(runner, *extra)
        assert result.exit_code == 2, result.output
        assert isinstance(result.exception, SystemExit)
        assert f"Invalid value for {option}" in result.output
        assert fragment in result.output
        mgr.deploy.assert_not_called()

    @pytest.mark.parametrize(
        "extra",
        [["--min-replicas", "2", "--max-replicas", "8"], ["--max-replicas", "3"]],
        ids=["min-and-max", "max-only"],
    )
    def test_bounds_without_a_metric_are_refused(self, runner, extra):
        result, mgr = self._deploy(runner, *extra)
        assert result.exit_code == 2, result.output
        assert "--autoscale-metric" in result.output
        assert "--replicas" in result.output
        mgr.deploy.assert_not_called()

    @pytest.mark.parametrize(
        ("extra", "fragment"),
        [
            (["--min-replicas", "5", "--max-replicas", "2"], "--max-replicas (2)"),
            (["--min-replicas", "12"], "--max-replicas (10, the default)"),
        ],
        ids=["explicit", "default-max"],
    )
    def test_a_maximum_below_the_minimum_is_refused(self, runner, extra, fragment):
        result, mgr = self._deploy(runner, *extra, "--autoscale-metric", "cpu")
        assert result.exit_code == 2, result.output
        assert fragment in result.output
        mgr.deploy.assert_not_called()

    def test_well_formed_values_reach_the_manager(self, runner):
        result, mgr = self._deploy(
            runner,
            "-e",
            "EMPTY=",
            "-e",
            "URL=http://example.com/?a=b",
            "-l",
            "team=ml",
            "--node-selector",
            "eks.amazonaws.com/instance-family=inf2",
            "--autoscale-metric",
            "gpu_memory:60",
            "--autoscale-metric",
            "cpu:150",
            "--max-replicas",
            "3",
        )
        assert result.exit_code == 0, result.output
        kwargs = mgr.deploy.call_args.kwargs
        assert kwargs["env"] == {"EMPTY": "", "URL": "http://example.com/?a=b"}
        assert kwargs["labels"] == {"team": "ml"}
        assert kwargs["node_selector"] == {"eks.amazonaws.com/instance-family": "inf2"}
        assert kwargs["autoscaling"] == {
            "enabled": True,
            "min_replicas": 1,
            "max_replicas": 3,
            "metrics": [{"type": "gpu_memory", "target": 60}, {"type": "cpu", "target": 150}],
        }

    def test_no_flags_send_no_maps_and_no_autoscaling(self, runner):
        result, mgr = self._deploy(runner)
        assert result.exit_code == 0, result.output
        kwargs = mgr.deploy.call_args.kwargs
        assert (kwargs["env"], kwargs["labels"], kwargs["node_selector"]) == (None, None, None)
        assert kwargs["autoscaling"] is None
