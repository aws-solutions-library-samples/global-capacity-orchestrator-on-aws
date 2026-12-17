"""Tests for the Region ``gco inference invoke`` and ``health`` send a request to.

An endpoint runs only in its ``target_regions``. When the caller names no
Region and the unpinned path could reach a Region without the endpoint, the
commands send the request to the regional API of a Region that runs it
(``cli.inference.choose_request_region``, driven here as a table), say so in
one line on stderr and leave stdout as it was. An explicit ``-r`` or
``--global-api``, and any failure to read what the choice needs, keep the
path the request took before.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner, Result

from cli.config import GCOConfig
from cli.inference import choose_request_region, endpoint_target_regions
from cli.main import cli

RUNNING = {"state": "running", "replicas_ready": 2, "replicas_desired": 2}
CREATING = {"state": "creating", "replicas_ready": 0, "replicas_desired": 2}
THREE_REGIONS = frozenset({"us-east-1", "us-west-2", "eu-west-1"})

#: The stderr line for the endpoint of :func:`_subset` in the commercial partition.
SUBSET_NOTE = (
    "ℹ my-llm runs in 2 of 3 Regions; sending the request to us-east-1 "
    "(pass --global-api to use the global endpoint)\n"
)

COMMANDS = {
    "invoke": ["inference", "invoke", "my-llm", "-p", "Hi"],
    "health": ["inference", "health", "my-llm"],
}


def _record(targets: Any, status: Any = None) -> dict[str, Any]:
    """An endpoint record with these ``target_regions`` and ``region_status``."""
    record: dict[str, Any] = {
        "endpoint_name": "my-llm",
        "ingress_path": "/inference/my-llm",
        "target_regions": targets,
        "spec": {
            "image": "vllm/vllm-openai:v0.34.0",
            "framework": "vllm",
            "args": ["--served-model-name", "served"],
        },
    }
    if status is not None:
        record["region_status"] = status
    return record


def _subset(status: dict[str, Any] | None = None) -> dict[str, Any]:
    """An endpoint in two of the three deployed Regions; by default us-east-1 is ready."""
    if status is None:
        status = {"us-west-2": CREATING, "us-east-1": RUNNING}
    return _record(["us-west-2", "us-east-1"], status)


# =============================================================================
# The choice
# =============================================================================


@pytest.mark.parametrize(
    ("record", "deployed", "options", "expected"),
    [
        pytest.param(
            _record(["us-east-1", "us-west-2", "eu-west-1"]),
            THREE_REGIONS,
            {},
            None,
            id="targets-cover-every-deployed-region",
        ),
        pytest.param(
            _record(["us-east-1", "us-west-2"]),
            {"us-east-1"},
            {},
            None,
            id="targets-cover-more-than-is-deployed",
        ),
        pytest.param(_record(["us-east-1"]), set(), {}, None, id="no-deployed-region-known"),
        pytest.param(_subset(), THREE_REGIONS, {}, "us-east-1", id="subset-first-ready-region"),
        pytest.param(
            _subset({"us-west-2": RUNNING, "us-east-1": RUNNING}),
            THREE_REGIONS,
            {},
            "us-west-2",
            id="subset-ready-regions-in-record-order",
        ),
        pytest.param(
            _subset({"us-west-2": CREATING, "us-east-1": CREATING}),
            THREE_REGIONS,
            {},
            "us-west-2",
            id="subset-none-ready-first-target",
        ),
        pytest.param(
            _record(["us-west-2"]), THREE_REGIONS, {}, "us-west-2", id="subset-no-status-yet"
        ),
        pytest.param(
            _record(["us-west-2", "us-east-1"], ["not", "a", "mapping"]),
            THREE_REGIONS,
            {},
            "us-west-2",
            id="status-not-a-mapping",
        ),
        pytest.param(
            _subset({"us-west-2": "running", "us-east-1": {"state": "running"}}),
            THREE_REGIONS,
            {},
            "us-west-2",
            id="status-entries-without-ready-replicas",
        ),
        pytest.param(
            _subset(
                {
                    "us-west-2": {"state": "running", "replicas_ready": True},
                    "us-east-1": {"state": "running", "replicas_ready": "2"},
                }
            ),
            THREE_REGIONS,
            {},
            "us-west-2",
            id="ready-count-must-be-a-number",
        ),
        pytest.param(
            _record(["us-west-2", "us-west-2", "", 7, "us-east-1"], {"us-east-1": RUNNING}),
            THREE_REGIONS,
            {},
            "us-east-1",
            id="junk-and-repeated-targets-skipped",
        ),
        pytest.param(_record("us-west-2"), THREE_REGIONS, {}, None, id="targets-not-a-list"),
        pytest.param(_record([None, ""]), THREE_REGIONS, {}, None, id="no-usable-target-names"),
        pytest.param({"endpoint_name": "my-llm"}, THREE_REGIONS, {}, None, id="no-targets-field"),
        pytest.param(
            _subset(),
            (),
            {"current_region": "us-west-2"},
            None,
            id="regional-mode-default-region-runs-it",
        ),
        pytest.param(
            _subset(),
            (),
            {"current_region": "eu-west-1"},
            "us-east-1",
            id="regional-mode-default-region-does-not",
        ),
        pytest.param(
            _record(["us-east-1"]),
            {"us-east-1"},
            {"current_region": "eu-west-1"},
            "us-east-1",
            id="regional-mode-ignores-coverage",
        ),
        pytest.param(
            _record(["cn-north-1", "cn-northwest-1"], {"cn-northwest-1": RUNNING}),
            {"cn-north-1", "cn-northwest-1"},
            {"global_route": False},
            "cn-northwest-1",
            id="no-global-route-chooses-even-with-full-coverage",
        ),
    ],
)
def test_choose_request_region(
    record: dict[str, Any], deployed: Any, options: dict[str, Any], expected: str | None
) -> None:
    assert choose_request_region(record, deployed, **options) == expected


def test_endpoint_target_regions_keeps_record_order_and_drops_junk() -> None:
    record = _record(["us-west-2", "us-east-1", "us-west-2", "", None])
    assert endpoint_target_regions(record) == ["us-west-2", "us-east-1"]
    assert endpoint_target_regions(_record("us-west-2")) == []
    assert endpoint_target_regions({}) == []


# =============================================================================
# invoke and health
# =============================================================================


@pytest.fixture(autouse=True)
def config() -> Iterator[GCOConfig]:
    """The configuration the root command hands the subcommands (commercial ``aws``)."""
    config = GCOConfig()
    with patch("cli.main.get_config", return_value=config):
        yield config


@pytest.fixture(autouse=True)
def cdk_regions() -> Iterator[dict[str, Any]]:
    """cdk.json's ``deployment_regions`` as the CLI reads it: the three Regions."""
    regions: dict[str, Any] = {"regional": sorted(THREE_REGIONS)}
    with patch("cli.config._load_cdk_json", return_value=regions):
        yield regions


@pytest.fixture(params=sorted(COMMANDS))
def command(request: pytest.FixtureRequest) -> list[str]:
    """The argv of ``invoke`` or ``health``; each test runs once with each."""
    return list(COMMANDS[request.param])


def _client(deployed: frozenset[str] = THREE_REGIONS) -> MagicMock:
    """An AWS client whose discovery finds ``deployed`` and whose requests succeed."""
    client = MagicMock()
    client.discover_regional_stacks.return_value = {region: MagicMock() for region in deployed}
    response = MagicMock()
    response.ok = True
    response.status_code = 200
    response.json.return_value = {"choices": [{"text": "Hello there"}], "data": [{"id": "m"}]}
    response.text = ""
    client.make_authenticated_request.return_value = response
    return client


def _run(args: list[str], record: Any, client: MagicMock) -> Result:
    """Run the CLI; ``record`` is what the endpoint read returns, or the error it raises."""
    manager = MagicMock()
    if isinstance(record, Exception):
        manager.get_endpoint.side_effect = record
    else:
        manager.get_endpoint.return_value = record
    with (
        patch("cli.inference.get_inference_manager", return_value=manager),
        patch("cli.aws_client.get_aws_client", return_value=client),
    ):
        return CliRunner().invoke(cli, args)


def _target_regions(client: MagicMock) -> list[Any]:
    """The ``target_region`` of each request the command sent."""
    calls = client.make_authenticated_request.call_args_list
    return [call.kwargs["target_region"] for call in calls]


def test_a_subset_endpoint_goes_to_its_first_ready_region(command: list[str]) -> None:
    client = _client()
    result = _run(command, _subset(), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == ["us-east-1"]
    assert result.stderr == SUBSET_NOTE
    client.get_regional_api_endpoint.assert_called_once_with("us-east-1")


def test_a_subset_endpoint_without_a_ready_region_goes_to_its_first(command: list[str]) -> None:
    client = _client()
    result = _run(command, _subset({"us-east-1": CREATING}), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == ["us-west-2"]
    assert "sending the request to us-west-2 " in result.stderr


def test_an_endpoint_in_every_deployed_region_keeps_the_global_path(command: list[str]) -> None:
    client = _client()
    result = _run(command, _record(["us-east-1", "us-west-2", "eu-west-1"]), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == [None]
    assert result.stderr == ""
    client.discover_regional_stacks.assert_called_once_with()
    client.get_regional_api_endpoint.assert_not_called()


def test_an_explicit_global_api_keeps_the_global_path(command: list[str]) -> None:
    client = _client()
    result = _run(["--global-api", *command], _subset(), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == [None]
    assert result.stderr == ""
    client.discover_regional_stacks.assert_not_called()


def test_an_explicit_region_is_kept(command: list[str]) -> None:
    client = _client()
    result = _run([*command, "-r", "eu-west-1"], _subset(), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == ["eu-west-1"]
    assert result.stderr == ""
    client.discover_regional_stacks.assert_not_called()


def _discovery_fails(client: MagicMock) -> None:
    client.discover_regional_stacks.side_effect = RuntimeError("Throttling")


def _no_regional_api(client: MagicMock) -> None:
    client.get_regional_api_endpoint.return_value = None


def _regional_api_lookup_fails(client: MagicMock) -> None:
    client.get_regional_api_endpoint.side_effect = RuntimeError("AccessDenied")


@pytest.mark.parametrize(
    "failure", [_discovery_fails, _no_regional_api, _regional_api_lookup_fails]
)
def test_a_choice_that_cannot_be_made_keeps_the_unpinned_path(
    command: list[str], failure: Callable[[MagicMock], None]
) -> None:
    client = _client()
    failure(client)
    result = _run(command, _subset(), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == [None]
    assert result.stderr == ""


def test_a_record_without_usable_target_regions_looks_nothing_up(command: list[str]) -> None:
    client = _client()
    result = _run(command, _record("us-east-1"), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == [None]
    assert result.stderr == ""
    client.discover_regional_stacks.assert_not_called()


@pytest.mark.parametrize(
    ("name", "error"),
    [("invoke", "Failed to invoke endpoint: boom"), ("health", "Health check failed: boom")],
)
def test_an_endpoint_read_failure_fails_as_before(name: str, error: str) -> None:
    client = _client()
    result = _run(COMMANDS[name], RuntimeError("boom"), client)
    assert result.exit_code != 0
    assert error in result.output
    client.discover_regional_stacks.assert_not_called()
    client.make_authenticated_request.assert_not_called()


def test_regional_mode_keeps_a_default_region_that_runs_the_endpoint(
    command: list[str], config: GCOConfig
) -> None:
    config.use_regional_api = True
    config.default_region = "us-east-1"
    client = _client()
    result = _run(command, _subset(), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == [None]
    assert result.stderr == ""
    client.discover_regional_stacks.assert_not_called()


def test_regional_mode_moves_off_a_default_region_without_the_endpoint(
    command: list[str],
) -> None:
    client = _client()
    result = _run(["--regional-api", "-r", "eu-west-1", *command], _subset(), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == ["us-east-1"]
    assert result.stderr == (
        "ℹ my-llm does not run in eu-west-1, the default Region; sending the request to "
        "us-east-1 (pass -r to choose the Region)\n"
    )
    client.discover_regional_stacks.assert_not_called()


def test_a_partition_without_global_accelerator_always_picks_a_region(
    command: list[str], config: GCOConfig
) -> None:
    config.api_gateway_region = "cn-northwest-1"
    client = _client(frozenset({"cn-north-1", "cn-northwest-1"}))
    record = _record(["cn-north-1", "cn-northwest-1"], {"cn-northwest-1": RUNNING})
    result = _run(command, record, client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == ["cn-northwest-1"]
    assert result.stderr == (
        "ℹ my-llm: the global API serves no inference requests in AWS China; sending the "
        "request to cn-northwest-1 (pass -r to choose the Region)\n"
    )
    client.discover_regional_stacks.assert_not_called()


def test_without_cdk_json_regions_the_global_path_is_kept_and_nothing_is_scanned(
    command: list[str], cdk_regions: dict[str, Any]
) -> None:
    """Outside a checkout, discovery would scan every AWS Region before each request."""
    cdk_regions.clear()
    client = _client()
    result = _run(command, _subset(), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == [None]
    assert result.stderr == ""
    client.discover_regional_stacks.assert_not_called()


def test_regional_mode_needs_no_cdk_json_regions(cdk_regions: dict[str, Any]) -> None:
    cdk_regions.clear()
    client = _client()
    result = _run(["--regional-api", "-r", "eu-west-1", *COMMANDS["health"]], _subset(), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == ["us-east-1"]


def test_an_api_gateway_region_the_sdk_does_not_know_keeps_the_global_route(
    config: GCOConfig,
) -> None:
    config.api_gateway_region = "zz-nowhere-1"
    client = _client()
    result = _run(COMMANDS["health"], _record(sorted(THREE_REGIONS)), client)
    assert result.exit_code == 0, result.output
    assert _target_regions(client) == [None]
    client.discover_regional_stacks.assert_called_once_with()


def test_invoke_json_output_is_only_the_response() -> None:
    client = _client()
    result = _run(["-o", "json", *COMMANDS["invoke"]], _subset(), client)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == client.make_authenticated_request.return_value.json()
    assert result.stderr == SUBSET_NOTE


def test_health_json_output_keeps_its_fields() -> None:
    client = _client()
    result = _run(["-o", "json", *COMMANDS["health"]], _subset(), client)
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert set(document) == {"endpoint", "status", "http_status", "latency_ms", "path", "body"}
    assert document["status"] == "healthy"
    assert result.stderr == SUBSET_NOTE


def test_a_streamed_invoke_names_the_region_before_the_request_line() -> None:
    client = _client()
    result = _run([*COMMANDS["invoke"], "--stream"], _subset(), client)
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert result.stderr == SUBSET_NOTE + "ℹ POST /inference/my-llm/v1/completions\n"


def test_invoke_sends_the_model_lookup_and_the_request_to_the_chosen_region() -> None:
    record = _subset()
    del record["spec"]["args"]
    client = _client()
    manager = MagicMock()
    manager.get_endpoint.return_value = record
    with (
        patch("cli.inference.get_inference_manager", return_value=manager),
        patch("cli.aws_client.get_aws_client", return_value=client) as get_client,
    ):
        result = CliRunner().invoke(cli, COMMANDS["invoke"])
    assert result.exit_code == 0, result.output
    paths = [call.kwargs["path"] for call in client.make_authenticated_request.call_args_list]
    assert paths == ["/inference/my-llm/v1/models", "/inference/my-llm/v1/completions"]
    assert _target_regions(client) == ["us-east-1", "us-east-1"]
    assert client.make_authenticated_request.call_args.kwargs["body"]["model"] == "m"
    # One client sends both, so the Region's regional API is looked up once.
    get_client.assert_called_once()
