"""Finished Mission sessions expire from the DynamoDB state table (moto). The
`DynamoDBBackend` in `gco_mcp/mission/state.py` writes a session saved as
`completed`, `terminated` or `failed` with `ttl` = its `ended_at` (UTC when it
has no offset, now when it is missing or unreadable) plus
`mission_state.retention_days`, writes a pending, running or paused session
without one (dropping a stale `ttl` its payload carries), leaves the caller's
session untouched, and drops `ttl` again on load. The retention comes from the
constructor or the SSM parameter `/<project>/mission-state-retention-days`
the global stack publishes; a missing parameter reads as 90 silently, one the
caller may not read or that holds anything but an integer from 1 to 3650 as
90 with a warning (all cached), and any other SSM failure as 90 for that save
only. `mission_state` in cdk.json defaults to 90 and fails validation outside
1-3650.

The missions table had no TTL and nothing deleted sessions, each up to 300 KiB.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from moto import mock_aws

import gco.services.aws_ssm as aws_ssm
from gco.config import config_loader
from gco.config.config_loader import ConfigLoader, ConfigValidationError
from gco_mcp.mission import SCHEMA_VERSION
from gco_mcp.mission import state as mission_state
from gco_mcp.mission.state import DynamoDBBackend
from tests._aws import client_error

ROOT = Path(__file__).resolve().parent.parent
DAY = 86_400
REGION = "us-east-2"
PARAMETER = "/acme/mission-state-retention-days"
ENDED_AT = "2027-01-15T08:00:00+00:00"
ENDED_EPOCH = 1_800_000_000


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SESSION_TOKEN": "testing",
        "AWS_DEFAULT_REGION": REGION,
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        boto3.client("dynamodb", region_name=REGION).create_table(
            TableName="acme-missions",
            KeySchema=[{"AttributeName": "session_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "session_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield boto3.resource("dynamodb", region_name=REGION).Table("acme-missions")


def _backend(**kwargs: Any) -> DynamoDBBackend:
    return DynamoDBBackend(table_name="acme-missions", project_name="acme", region=REGION, **kwargs)


def _session(status: str, **extra: Any) -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "session_id": f"mission-{status}",
        "directive_text": "keep the training job healthy",
        "criteria": [],
        "budget": {"max_iterations": 10, "max_wall_clock_seconds": 3600},
        "tool_allowlist": ["list_jobs"],
        "checkpoint_cadence": {"kind": "every_iteration"},
        "stagnation_threshold": 3,
        "use_sampling": False,
        "allow_scripted_strategies": False,
        "status": status,
        "created_at": "2027-01-01T00:00:00+00:00",
        "iterations": [],
        "no_progress_counter": 0,
        **extra,
    }


def _stored_ttl(table: Any, session_id: str) -> int | None:
    value = table.get_item(Key={"session_id": session_id})["Item"].get("ttl")
    return None if value is None else int(value)


class TestFinishedSessionsExpire:
    @pytest.mark.parametrize("status", ["completed", "terminated", "failed"])
    def test_a_finished_session_is_written_with_its_expiry(self, aws: Any, status: str) -> None:
        _backend(retention_days=30).save_session(_session(status, ended_at=ENDED_AT))
        assert _stored_ttl(aws, f"mission-{status}") == ENDED_EPOCH + 30 * DAY

    @pytest.mark.parametrize("status", ["pending", "running", "paused"])
    def test_an_unfinished_session_never_carries_one(self, aws: Any, status: str) -> None:
        """Even a payload that still carries a stale ``ttl`` is written without it."""
        session = _session(status, ttl=ENDED_EPOCH)
        _backend(retention_days=30).save_session(session)
        assert _stored_ttl(aws, f"mission-{status}") is None
        assert session["ttl"] == ENDED_EPOCH

    def test_saving_leaves_the_callers_session_unchanged(self, aws: Any) -> None:
        session = _session("completed", ended_at=ENDED_AT)
        _backend(retention_days=30).save_session(session)
        assert "ttl" not in session

    def test_a_session_ended_without_an_offset_counts_as_utc(self, aws: Any) -> None:
        _backend(retention_days=1).save_session(
            _session("completed", ended_at="2027-01-15T08:00:00")
        )
        assert _stored_ttl(aws, "mission-completed") == ENDED_EPOCH + DAY

    @pytest.mark.parametrize("ended_at", [None, "not a time", 1_800_000_000])
    def test_a_session_without_a_readable_end_counts_from_now(
        self, aws: Any, ended_at: object
    ) -> None:
        extra = {} if ended_at is None else {"ended_at": ended_at}
        before = int(datetime.now(UTC).timestamp())
        _backend(retention_days=2).save_session(_session("failed", **extra))
        after = int(datetime.now(UTC).timestamp())
        stored = _stored_ttl(aws, "mission-failed")
        assert stored is not None
        assert before + 2 * DAY <= stored <= after + 2 * DAY

    def test_loading_drops_the_ttl_attribute(self, aws: Any) -> None:
        """A session loaded from DynamoDB has the filesystem backend's shape."""
        backend = _backend(retention_days=30)
        session = _session("completed", ended_at=ENDED_AT)
        backend.save_session(session)
        assert backend.load_session("mission-completed") == session


class TestRetentionFromSsm:
    """``/<project>/mission-state-retention-days``, read the first time it is needed."""

    @staticmethod
    def _publish(value: str) -> None:
        boto3.client("ssm", region_name=REGION).put_parameter(
            Name=PARAMETER, Value=value, Type="String"
        )

    def test_the_published_value_applies_and_is_read_once(
        self, aws: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._publish("30")
        reads: list[str] = []
        real = aws_ssm.get_ssm_parameter

        def counting(name: str, **kwargs: Any) -> str:
            reads.append(name)
            return real(name, **kwargs)

        monkeypatch.setattr(aws_ssm, "get_ssm_parameter", counting)
        backend = _backend()
        backend.save_session(_session("running"))
        assert reads == []
        backend.save_session(_session("completed", ended_at=ENDED_AT))
        backend.save_session(_session("failed", ended_at=ENDED_AT))

        assert reads == [PARAMETER]
        assert _stored_ttl(aws, "mission-completed") == ENDED_EPOCH + 30 * DAY
        assert _stored_ttl(aws, "mission-failed") == ENDED_EPOCH + 30 * DAY

    def test_a_global_stack_without_the_parameter_means_ninety_days(
        self, aws: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        backend = _backend()
        with caplog.at_level(logging.WARNING, logger="gco_mcp.mission.state"):
            backend.save_session(_session("completed", ended_at=ENDED_AT))
        assert _stored_ttl(aws, "mission-completed") == ENDED_EPOCH + 90 * DAY
        assert backend._retention_days == 90
        assert [record for record in caplog.records if record.name == "gco_mcp.mission.state"] == []

    @pytest.mark.parametrize("value", ["ninety", "0", "3651", "1.5"])
    def test_a_malformed_value_means_ninety_days_with_a_warning(
        self, aws: Any, caplog: pytest.LogCaptureFixture, value: str
    ) -> None:
        self._publish(value)
        backend = _backend()
        with caplog.at_level(logging.WARNING, logger="gco_mcp.mission.state"):
            backend.save_session(_session("completed", ended_at=ENDED_AT))
        assert _stored_ttl(aws, "mission-completed") == ENDED_EPOCH + 90 * DAY
        assert backend._retention_days == 90
        assert f"SSM parameter {PARAMETER} holds {value!r}" in caplog.text

    @pytest.mark.parametrize("code", ["AccessDeniedException", "NotAuthorized"])
    def test_a_parameter_the_caller_may_not_read_means_ninety_days(
        self,
        aws: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        code: str,
    ) -> None:
        def denied(name: str, **kwargs: Any) -> str:
            raise client_error(code, operation="GetParameter")

        monkeypatch.setattr(aws_ssm, "get_ssm_parameter", denied)
        backend = _backend()
        with caplog.at_level(logging.WARNING, logger="gco_mcp.mission.state"):
            backend.save_session(_session("completed", ended_at=ENDED_AT))
        assert _stored_ttl(aws, "mission-completed") == ENDED_EPOCH + 90 * DAY
        assert backend._retention_days == 90
        assert f"Not allowed to read SSM parameter {PARAMETER} ({code})" in caplog.text
        assert "Allow ssm:GetParameter on it" in caplog.text

    @pytest.mark.parametrize(
        ("error", "named"),
        [
            (client_error("ThrottlingException", operation="GetParameter"), "ThrottlingException"),
            (
                EndpointConnectionError(endpoint_url="https://ssm.invalid"),
                "EndpointConnectionError",
            ),
        ],
    )
    def test_any_other_failure_means_ninety_days_for_that_save_only(
        self,
        aws: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        error: Exception,
        named: str,
    ) -> None:
        def failing(name: str, **kwargs: Any) -> str:
            raise error

        real = aws_ssm.get_ssm_parameter
        monkeypatch.setattr(aws_ssm, "get_ssm_parameter", failing)
        backend = _backend()
        with caplog.at_level(logging.WARNING, logger="gco_mcp.mission.state"):
            backend.save_session(_session("completed", ended_at=ENDED_AT))
        assert _stored_ttl(aws, "mission-completed") == ENDED_EPOCH + 90 * DAY
        assert backend._retention_days is None
        assert named in caplog.text
        assert "the next save reads it again" in caplog.text

        self._publish("30")
        monkeypatch.setattr(aws_ssm, "get_ssm_parameter", real)
        backend.save_session(_session("failed", ended_at=ENDED_AT))
        assert _stored_ttl(aws, "mission-failed") == ENDED_EPOCH + 30 * DAY


def _loader(valid_cdk_context: dict[str, Any], **blocks: Any) -> ConfigLoader:
    return ConfigLoader(cdk.App(context={**valid_cdk_context, **blocks}))


class TestMissionStateConfig:
    def test_a_cdk_json_without_the_block_gets_ninety_days(
        self, valid_cdk_context: dict[str, Any]
    ) -> None:
        assert _loader(valid_cdk_context).get_mission_state_config() == {"retention_days": 90}

    @pytest.mark.parametrize("days", [1, 30, 3650])
    def test_a_value_in_range_is_used(self, valid_cdk_context: dict[str, Any], days: int) -> None:
        loader = _loader(valid_cdk_context, mission_state={"retention_days": days})
        assert loader.get_mission_state_config() == {"retention_days": days}

    @pytest.mark.parametrize("bad", [0, 3651, -1, True, "90", 1.5])
    def test_anything_else_fails_validation(
        self, valid_cdk_context: dict[str, Any], bad: Any
    ) -> None:
        with pytest.raises(ConfigValidationError, match=r"mission_state\.retention_days must be"):
            _loader(valid_cdk_context, mission_state={"retention_days": bad})

    def test_an_unknown_key_fails_validation(self, valid_cdk_context: dict[str, Any]) -> None:
        with pytest.raises(ConfigValidationError, match="mission_state"):
            _loader(valid_cdk_context, mission_state={"retention": 30})

    def test_the_backend_the_config_loader_and_cdk_json_agree(self) -> None:
        shipped = json.loads((ROOT / "cdk.json").read_text(encoding="utf-8"))["context"]
        assert (
            mission_state.DEFAULT_SESSION_RETENTION_DAYS
            == config_loader.DEFAULT_RECORD_RETENTION_DAYS
            == shipped["mission_state"]["retention_days"]
            == 90
        )
        assert (
            config_loader.RECORD_RETENTION_DAYS_RANGE[1]
            == mission_state._MAX_SESSION_RETENTION_DAYS
        )
