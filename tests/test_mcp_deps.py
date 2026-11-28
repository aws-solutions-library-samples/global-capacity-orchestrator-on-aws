"""Tests for the MCP ``deps_scan`` tool (gco_mcp/tools/deps.py). The MCP
`deps_scan` tool — ungated low-risk/observability registration (not `safe`,
since the full scan pip-installs into the server's environment, so a swarm
treats it as mutating), argv translation to `gco deps scan` (with
`--nodepools-only`) including the widened `timeout_seconds`, pass-through of
`cli_runner`'s JSON error envelopes, and the unparseable-output guard.
"""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import gco_mcp.run_mcp as run_mcp  # registers tools on the shared server


def _run(coro):
    return asyncio.run(coro)


def test_deps_scan_is_registered_ungated_and_not_safe() -> None:
    """The tool registers unconditionally, tagged as a mutating (low-risk) tool.

    A full scan pip-installs the project's extras into the server's own
    environment, so it must not carry the read-only ``safe`` tag: a swarm
    uses that tag to decide which tools two children may share.
    """
    from gco_mcp.mission import swarm

    tool = _run(run_mcp.mcp.get_tool("deps_scan"))
    assert tool is not None
    assert {"low-risk", "observability"} <= set(tool.tags)
    assert "safe" not in tool.tags
    assert not swarm._is_safe_tool("deps_scan", {"deps_scan": tool.tags})


def test_full_scan_argv_and_timeout() -> None:
    canned = json.dumps({"has_drift": True, "scan_complete": True, "report_markdown": "# r"})
    with patch("gco_mcp.cli_runner._run_cli_async", new=AsyncMock(return_value=canned)) as runner:
        result = _run(run_mcp.deps_scan())
    runner.assert_awaited_once_with("deps", "scan", timeout_seconds=1800)
    assert json.loads(result)["has_drift"] is True


def test_nodepools_only_argv_and_tighter_timeout() -> None:
    canned = json.dumps({"nodepools_only": True, "has_drift": False})
    with patch("gco_mcp.cli_runner._run_cli_async", new=AsyncMock(return_value=canned)) as runner:
        result = _run(run_mcp.deps_scan(nodepools_only=True))
    runner.assert_awaited_once_with("deps", "scan", "--nodepools-only", timeout_seconds=300)
    assert json.loads(result)["nodepools_only"] is True


def test_cli_error_envelope_passes_through() -> None:
    """cli_runner's own JSON error envelopes are returned verbatim."""
    envelope = json.dumps({"error": "Command timed out after 1800 seconds"})
    with patch("gco_mcp.cli_runner._run_cli_async", new=AsyncMock(return_value=envelope)):
        result = _run(run_mcp.deps_scan())
    assert json.loads(result)["error"].startswith("Command timed out")


def test_unparseable_output_is_wrapped() -> None:
    with patch("gco_mcp.cli_runner._run_cli_async", new=AsyncMock(return_value="not json at all")):
        result = _run(run_mcp.deps_scan())
    payload = json.loads(result)
    assert payload["error"] == "deps scan produced unparseable output"
    assert payload["raw"] == "not json at all"
