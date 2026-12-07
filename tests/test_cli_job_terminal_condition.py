"""Why a Job ended: Get Job's `Failed` or `Complete` condition and its
`spec.backoffLimit`, carried into the CLI's `JobInfo` as `terminal_condition`
and `backoff_limit`, printed by `gco jobs get` as a "How the Job ended" block in
table mode, kept in `-o json`, and returned by the MCP `get_job` tool, which
runs `gco jobs get`.

Each Job case starts from the Kubernetes object the regional API reads and goes
through the API's serializer (`_parse_job_to_dict`) and the CLI's parser, so
the conditions keep the shape the Job controller gives them: a Job failed for
`BackoffLimitExceeded`, one a pod failure policy's `FailJob` rule failed
(`PodFailurePolicy`, its message naming the container and the exit code), one
past `activeDeadlineSeconds` (`DeadlineExceeded`), one that completed, and ones
that have not ended (running, suspended, or still terminating their last pods
under `FailureTarget`), which report none. Also: a TrainJob's condition, and
responses whose conditions or backoff limit are missing or malformed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from kubernetes.client import (
    V1Container,
    V1Job,
    V1JobCondition,
    V1JobSpec,
    V1JobStatus,
    V1ObjectMeta,
    V1PodSpec,
    V1PodTemplateSpec,
)

from cli.jobs import JobInfo, JobManager, parse_job_info, terminal_condition
from gco.services.api_shared import _parse_job_to_dict

ENDED = datetime(2026, 1, 15, 10, 24, 12, tzinfo=UTC)
BACKOFF_MESSAGE = "Job has reached the specified backoff limit"
FAIL_JOB_MESSAGE = (
    "Container main for pod gco-jobs/trial-1-x7k2p failed with exit code 42 "
    "matching FailJob rule at index 0"
)
DEADLINE_MESSAGE = "Job was active longer than specified deadline"
COMPLETED_MESSAGE = "Reached expected number of succeeded pods"


def _condition(type_: str, reason: str | None, message: str | None) -> V1JobCondition:
    return V1JobCondition(
        type=type_,
        status="True",
        reason=reason,
        message=message,
        last_transition_time=ENDED,
    )


def _failed(reason: str, message: str) -> list[V1JobCondition]:
    """The conditions a Job controller of Kubernetes 1.31 or later leaves on a failed Job."""
    return [_condition("FailureTarget", reason, message), _condition("Failed", reason, message)]


def _api_job(
    conditions: list[V1JobCondition] | None,
    *,
    backoff_limit: int | None = 6,
    active: int = 0,
    failed: int = 0,
    succeeded: int = 0,
) -> dict[str, Any]:
    """What Get Job returns for a Job object with these conditions."""
    job = V1Job(
        metadata=V1ObjectMeta(name="trial-1", namespace="gco-jobs", uid="job-uid-1"),
        spec=V1JobSpec(
            backoff_limit=backoff_limit,
            template=V1PodTemplateSpec(
                spec=V1PodSpec(containers=[V1Container(name="main", image="trainer:1")])
            ),
        ),
        status=V1JobStatus(
            active=active, failed=failed, succeeded=succeeded, conditions=conditions
        ),
    )
    return {"cluster_id": "gco-us-east-1", "region": "us-east-1", **_parse_job_to_dict(job)}


class TestTheConditionThatEndedTheJob:
    def test_a_job_past_its_backoff_limit(self) -> None:
        info = parse_job_info(
            _api_job(_failed("BackoffLimitExceeded", BACKOFF_MESSAGE), backoff_limit=0, failed=1),
            "us-east-1",
        )
        assert info.status == "failed"
        assert info.terminal_condition == {
            "type": "Failed",
            "reason": "BackoffLimitExceeded",
            "message": BACKOFF_MESSAGE,
            "lastTransitionTime": ENDED.isoformat(),
        }
        assert (info.backoff_limit, info.failed_pods) == (0, 1)

    def test_a_job_a_fail_job_rule_failed_names_the_container_and_exit_code(self) -> None:
        info = parse_job_info(
            _api_job(_failed("PodFailurePolicy", FAIL_JOB_MESSAGE), failed=1), "us-east-1"
        )
        condition = info.terminal_condition
        assert condition is not None
        assert (condition["type"], condition["reason"]) == ("Failed", "PodFailurePolicy")
        assert "Container main" in condition["message"]
        assert "exit code 42" in condition["message"]
        assert info.backoff_limit == 6

    def test_a_job_past_its_deadline(self) -> None:
        info = parse_job_info(
            _api_job(_failed("DeadlineExceeded", DEADLINE_MESSAGE), active=0), "us-east-1"
        )
        assert info.terminal_condition is not None
        assert info.terminal_condition["reason"] == "DeadlineExceeded"
        assert info.terminal_condition["message"] == DEADLINE_MESSAGE

    def test_a_job_that_completed(self) -> None:
        conditions = [
            _condition("SuccessCriteriaMet", "CompletionsReached", COMPLETED_MESSAGE),
            _condition("Complete", "CompletionsReached", COMPLETED_MESSAGE),
        ]
        info = parse_job_info(_api_job(conditions, succeeded=1), "us-east-1")
        assert info.status == "succeeded"
        assert info.terminal_condition == {
            "type": "Complete",
            "reason": "CompletionsReached",
            "message": COMPLETED_MESSAGE,
            "lastTransitionTime": ENDED.isoformat(),
        }

    @pytest.mark.parametrize(
        ("conditions", "active"),
        [
            pytest.param(None, 1, id="running"),
            pytest.param(
                [_condition("Suspended", "JobSuspended", "Job suspended")], 0, id="suspended"
            ),
            pytest.param(
                [_condition("FailureTarget", "BackoffLimitExceeded", BACKOFF_MESSAGE)],
                1,
                id="last-pods-still-terminating",
            ),
            pytest.param(
                [V1JobCondition(type="Failed", status="False", reason="BackoffLimitExceeded")],
                1,
                id="failed-condition-not-true",
            ),
        ],
    )
    def test_a_job_that_has_not_ended_has_none(
        self, conditions: list[V1JobCondition] | None, active: int
    ) -> None:
        info = parse_job_info(_api_job(conditions, backoff_limit=2, active=active), "us-east-1")
        assert info.status in ("running", "pending")
        assert info.terminal_condition is None
        assert info.backoff_limit == 2

    def test_fields_the_condition_lacks_are_null(self) -> None:
        info = parse_job_info(_api_job([_condition("Failed", None, None)]), "us-east-1")
        assert info.terminal_condition == {
            "type": "Failed",
            "reason": None,
            "message": None,
            "lastTransitionTime": ENDED.isoformat(),
        }


class TestMalformedResponses:
    @pytest.mark.parametrize(
        "status",
        [
            {},
            {"conditions": None},
            {"conditions": "Failed"},
            {"conditions": {"type": "Failed", "status": "True"}},
            {"conditions": ["Failed", 3, None]},
            {"conditions": [{"type": "Complete"}]},
        ],
    )
    def test_no_terminal_condition_is_read_from_a_malformed_status(self, status: Any) -> None:
        assert terminal_condition(status) is None

    def test_values_that_are_not_strings_are_null(self) -> None:
        condition = terminal_condition(
            {
                "conditions": [
                    {
                        "type": "Failed",
                        "status": "True",
                        "reason": 7,
                        "message": ["x"],
                        "lastTransitionTime": 1700000000,
                    }
                ]
            }
        )
        assert condition == {
            "type": "Failed",
            "reason": None,
            "message": None,
            "lastTransitionTime": None,
        }

    def test_the_first_terminal_condition_speaks_for_the_job(self) -> None:
        condition = terminal_condition(
            {
                "conditions": [
                    {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"},
                    {"type": "Complete", "status": "True", "reason": "CompletionsReached"},
                ]
            }
        )
        assert condition is not None
        assert condition["reason"] == "BackoffLimitExceeded"

    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            ({"backoffLimit": 0}, 0),
            ({"backoffLimit": 6}, 6),
            ({}, None),
            ({"backoffLimit": None}, None),
            ({"backoffLimit": True}, None),
            ({"backoffLimit": "6"}, None),
        ],
    )
    def test_the_backoff_limit_is_an_integer_or_null(self, spec: Any, expected: Any) -> None:
        payload = {"metadata": {"name": "trial-1"}, "status": {}, "spec": spec}
        assert parse_job_info(payload, "us-east-1").backoff_limit == expected


class TestTrainJob:
    def test_a_failed_trainjob_reports_its_condition_and_no_backoff_limit(self) -> None:
        manager = JobManager.__new__(JobManager)
        resource = {
            "metadata": {"name": "trainer", "namespace": "gco-jobs"},
            "spec": {"trainer": {"numNodes": 2, "image": "trainer:1"}},
            "status": {
                "conditions": [
                    {
                        "type": "Failed",
                        "status": "True",
                        "reason": "TrainJobFailed",
                        "message": "trainer-node-0 failed",
                        "lastTransitionTime": "2026-01-15T10:24:12Z",
                    }
                ],
                "jobsStatus": [{"name": "node", "failed": 1}],
            },
        }
        info = manager._parse_trainjob_info(resource, "us-east-1")
        assert info.status == "failed"
        assert info.terminal_condition == {
            "type": "Failed",
            "reason": "TrainJobFailed",
            "message": "trainer-node-0 failed",
            "lastTransitionTime": "2026-01-15T10:24:12Z",
        }
        assert info.backoff_limit is None

    def test_a_running_trainjob_has_none(self) -> None:
        manager = JobManager.__new__(JobManager)
        resource = {
            "metadata": {"name": "trainer"},
            "status": {"jobsStatus": [{"name": "node", "active": 2}]},
        }
        info = manager._parse_trainjob_info(resource, "us-east-1")
        assert info.status == "running"
        assert info.terminal_condition is None


def _manager(payload: dict[str, Any]) -> JobManager:
    """A JobManager whose regional API answers Get Job with ``payload``."""
    manager = JobManager.__new__(JobManager)
    manager._aws_client = MagicMock()
    manager._aws_client.get_job_details.return_value = payload
    manager.config = MagicMock(default_region="us-east-1")
    return manager


def _invoke(args: list[str], payload: dict[str, Any]) -> str:
    from cli.main import cli

    with patch("cli.commands.jobs_cmd.get_job_manager", return_value=_manager(payload)):
        result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    return result.output


class TestJobsGet:
    def test_the_table_says_how_the_job_ended(self) -> None:
        output = _invoke(
            ["jobs", "get", "trial-1", "-r", "us-east-1"],
            _api_job(_failed("BackoffLimitExceeded", BACKOFF_MESSAGE), backoff_limit=0, failed=1),
        )
        assert "How the Job ended" in output
        assert f"Failed: BackoffLimitExceeded at {ENDED.isoformat()}" in output
        assert BACKOFF_MESSAGE in output
        assert "Backoff limit: 0 (failed pods: 1)" in output

    def test_the_table_quotes_a_fail_job_rule(self) -> None:
        output = _invoke(
            ["jobs", "get", "trial-1", "-r", "us-east-1"],
            _api_job(_failed("PodFailurePolicy", FAIL_JOB_MESSAGE), failed=1),
        )
        assert "Failed: PodFailurePolicy" in output
        assert FAIL_JOB_MESSAGE in output

    def test_a_running_job_prints_no_ending(self) -> None:
        output = _invoke(["jobs", "get", "trial-1", "-r", "us-east-1"], _api_job(None, active=1))
        assert "How the Job ended" not in output

    def test_a_condition_without_reason_message_or_time(self) -> None:
        from cli.commands.jobs_cmd import _print_job_ending

        job = JobInfo(
            name="trial-1",
            namespace="gco-jobs",
            region="us-east-1",
            status="failed",
            terminal_condition={"type": "Failed", "reason": None, "message": None},
        )
        with patch("builtins.print") as printed:
            _print_job_ending(job)
        lines = [call.args[0] for call in printed.call_args_list]
        assert "  Failed: no reason" in lines
        # No message line, and no backoff limit line without a backoff limit.
        assert not any("Backoff limit" in line for line in lines)
        assert len(lines) == 3

    def test_json_carries_both_fields(self) -> None:
        output = _invoke(
            ["-o", "json", "jobs", "get", "trial-1", "-r", "us-east-1"],
            _api_job(_failed("PodFailurePolicy", FAIL_JOB_MESSAGE), backoff_limit=3, failed=1),
        )
        document = json.loads(output)
        assert document["terminal_condition"] == {
            "type": "Failed",
            "reason": "PodFailurePolicy",
            "message": FAIL_JOB_MESSAGE,
            "lastTransitionTime": ENDED.isoformat(),
        }
        assert document["backoff_limit"] == 3
        assert document["failed_pods"] == 1
        assert "How the Job ended" not in output

    def test_json_of_a_running_job_has_a_null_condition(self) -> None:
        output = _invoke(
            ["-o", "json", "jobs", "get", "trial-1", "-r", "us-east-1"],
            _api_job(None, backoff_limit=4, active=1),
        )
        document = json.loads(output)
        assert document["terminal_condition"] is None
        assert document["backoff_limit"] == 4


class TestMcpGetJob:
    """The MCP tool returns what ``gco --output json jobs get`` prints."""

    @staticmethod
    def _call(payload: dict[str, Any]) -> dict[str, Any]:
        from cli.main import cli
        from gco_mcp import run_mcp

        def run_gco(cmd: list[str], **_: Any) -> MagicMock:
            with patch("cli.commands.jobs_cmd.get_job_manager", return_value=_manager(payload)):
                result = CliRunner().invoke(cli, cmd[1:])
            return MagicMock(returncode=result.exit_code, stdout=result.output, stderr="")

        with patch("gco_mcp.cli_runner.subprocess.run", side_effect=run_gco) as run:
            document: dict[str, Any] = json.loads(run_mcp.get_job("trial-1", "us-east-1"))
        assert run.call_args.args[0][1:] == [
            "--output",
            "json",
            "jobs",
            "get",
            "trial-1",
            "-r",
            "us-east-1",
            "-n",
            "gco-jobs",
        ]
        return document

    def test_a_job_past_its_backoff_limit(self) -> None:
        document = self._call(
            _api_job(_failed("BackoffLimitExceeded", BACKOFF_MESSAGE), backoff_limit=0, failed=1)
        )
        assert document["terminal_condition"]["reason"] == "BackoffLimitExceeded"
        assert document["terminal_condition"]["message"] == BACKOFF_MESSAGE
        assert document["backoff_limit"] == 0

    def test_a_job_a_fail_job_rule_failed(self) -> None:
        document = self._call(_api_job(_failed("PodFailurePolicy", FAIL_JOB_MESSAGE), failed=1))
        assert document["terminal_condition"]["reason"] == "PodFailurePolicy"
        assert document["terminal_condition"]["message"] == FAIL_JOB_MESSAGE

    def test_a_running_job(self) -> None:
        document = self._call(_api_job(None, active=1))
        assert document["terminal_condition"] is None

    def test_the_tool_description_names_the_fields(self) -> None:
        import asyncio

        from gco_mcp import run_mcp

        tool = asyncio.run(run_mcp.mcp.get_tool("get_job"))
        description = tool.description or ""
        for word in (
            "terminal_condition",
            "backoff_limit",
            "BackoffLimitExceeded",
            "PodFailurePolicy",
        ):
            assert word in description, word
