"""The MCP quota tools (gco_mcp/tools/quotas.py) and the `gco quotas` argv each one builds.

`quotas_list`, `quotas_search` and `quotas_history` register by default as
safe reads. `request_quota_increase` registers only under
`GCO_ENABLE_QUOTA_REQUESTS` (or the umbrella flag), as a low-risk write that
passes `-y` because the CLI cannot prompt the MCP client, and puts the quota
after `--` so a value that starts with a dash stays a value.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
from collections.abc import Iterator
from unittest.mock import patch

import pytest

import gco_mcp.run_mcp as run_mcp  # registers tools on the shared server

READS = ("quotas_list", "quotas_search", "quotas_history")
GATED = "request_quota_increase"
FLAG = "GCO_ENABLE_QUOTA_REQUESTS"


def _tool_tags() -> dict[str, set[str]]:
    return {tool.name: set(tool.tags) for tool in asyncio.run(run_mcp.mcp._list_tools())}


def _strip_gated_tool() -> None:
    with contextlib.suppress(Exception):
        run_mcp.mcp.local_provider.remove_tool(GATED)


@pytest.fixture
def gated() -> Iterator[None]:
    """``request_quota_increase`` registered for one test, and gone again after it."""
    with patch.dict(os.environ, {FLAG: "true"}):
        importlib.reload(run_mcp)
        yield
    _strip_gated_tool()
    importlib.reload(run_mcp)
    _strip_gated_tool()


def _argv(call: object) -> list[str]:
    return list(call.args)  # type: ignore[attr-defined]


class TestRegistration:
    def test_the_reads_register_by_default_as_safe(self) -> None:
        tags = _tool_tags()
        for name in READS:
            assert tags[name] == {"safe", "quotas"}, name

    def test_the_request_tool_needs_its_flag(self) -> None:
        _strip_gated_tool()
        importlib.reload(run_mcp)
        assert GATED not in _tool_tags()
        assert GATED not in run_mcp.__all__

    def test_the_flag_registers_the_request_tool_as_low_risk(self, gated: None) -> None:
        assert _tool_tags()[GATED] == {"low-risk", "quotas"}
        assert GATED in run_mcp.__all__


class TestReadArgv:
    @pytest.mark.parametrize(
        ("kwargs", "argv"),
        [
            ({}, ["quotas", "list"]),
            (
                {"regions": ["us-east-1", "us-west-2"], "service": "bedrock"},
                ["quotas", "list", "-r", "us-east-1", "-r", "us-west-2", "--service", "bedrock"],
            ),
        ],
    )
    def test_quotas_list(self, kwargs: dict[str, object], argv: list[str]) -> None:
        with patch("gco_mcp.cli_runner._run_cli", return_value="{}") as run_cli:
            assert run_mcp.quotas_list(**kwargs) == "{}"
        assert _argv(run_cli.call_args) == argv

    @pytest.mark.parametrize(
        ("kwargs", "argv"),
        [
            (
                {"service_code": "ec2", "text": "elastic ip"},
                ["quotas", "search", "--", "ec2", "elastic ip"],
            ),
            (
                {"service_code": "bedrock", "text": "-kimi", "region": "us-east-1"},
                ["quotas", "search", "-r", "us-east-1", "--", "bedrock", "-kimi"],
            ),
        ],
    )
    def test_quotas_search(self, kwargs: dict[str, object], argv: list[str]) -> None:
        with patch("gco_mcp.cli_runner._run_cli", return_value="{}") as run_cli:
            run_mcp.quotas_search(**kwargs)
        assert _argv(run_cli.call_args) == argv

    @pytest.mark.parametrize(
        ("kwargs", "argv"),
        [
            ({}, ["quotas", "history"]),
            (
                {
                    "regions": ["us-east-1"],
                    "open_only": True,
                    "status": "CASE_OPENED",
                    "service_code": "bedrock",
                },
                [
                    "quotas",
                    "history",
                    "-r",
                    "us-east-1",
                    "--open",
                    "--status",
                    "CASE_OPENED",
                    "--service-code",
                    "bedrock",
                ],
            ),
        ],
    )
    def test_quotas_history(self, kwargs: dict[str, object], argv: list[str]) -> None:
        with patch("gco_mcp.cli_runner._run_cli", return_value="{}") as run_cli:
            run_mcp.quotas_history(**kwargs)
        assert _argv(run_cli.call_args) == argv


class TestRequestArgv:
    @pytest.mark.parametrize(
        ("kwargs", "argv"),
        [
            (
                {"quota": "g", "value": 1024.0},
                ["quotas", "request", "-y", "--value", "1024.0", "--", "g"],
            ),
            (
                {
                    "instance_type": "p5.48xlarge",
                    "instances": 2,
                    "spot": True,
                    "regions": ["us-east-1"],
                    "dry_run": True,
                },
                [
                    "quotas",
                    "request",
                    "-y",
                    "-r",
                    "us-east-1",
                    "--instance-type",
                    "p5.48xlarge",
                    "--instances",
                    "2",
                    "--spot",
                    "--dry-run",
                ],
            ),
            (
                {"quota": "L-0263D0A3", "service_code": "ec2", "value": 20.0},
                [
                    "quotas",
                    "request",
                    "-y",
                    "--value",
                    "20.0",
                    "--service-code",
                    "ec2",
                    "--",
                    "L-0263D0A3",
                ],
            ),
        ],
    )
    def test_request_quota_increase(
        self, gated: None, kwargs: dict[str, object], argv: list[str]
    ) -> None:
        with patch("gco_mcp.cli_runner._run_cli", return_value="{}") as run_cli:
            run_mcp.request_quota_increase(**kwargs)
        assert _argv(run_cli.call_args) == argv
