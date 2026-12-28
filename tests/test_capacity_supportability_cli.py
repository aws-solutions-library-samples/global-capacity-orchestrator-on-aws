"""CLI tests for exact-amount Capacity Manager supportability reads."""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import yaml
from botocore.exceptions import ClientError, NoCredentialsError
from click.testing import CliRunner

from cli.main import cli
from tests._aws import client_error


@pytest.fixture(autouse=True)
def config_switch():
    """cdk.json's shipped block is disabled; most tests exercise the table read."""
    with patch("cli.config.load_cdk_supportability_enabled", return_value=None) as loaded:
        yield loaded


def _document(**overrides):
    document = {
        "enabled": True,
        "market": "on-demand",
        "unit": "instances",
        "amount": 4,
        "instance_type": "g5.xlarge",
        "region": "us-east-1",
        "collector": {"status": "complete"},
        "snapshot_id": "snap1",
        "scores": {
            "use1-az1": {"state": "observed", "score": "high"},
            "use1-az2": {"state": "observed", "score": "low"},
        },
        "coverage": {"best_observed_az": "use1-az1", "best_observed_score": "high"},
        "observed_at": "2026-01-01T00:00:00+00:00",
        "valid_until": "2026-01-01T02:00:00+00:00",
        "stale": False,
        "state": "observed",
        "note": "Point-in-time advisory; not a launch guarantee.",
    }
    document.update(overrides)
    return document


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_supportability_table_renders_per_az_rows(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document()
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli,
        ["capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1", "--amount", "4"],
    )

    assert result.exit_code == 0, result.output
    assert "use1-az1" in result.output
    assert "high" in result.output
    assert store.current_document.call_args.args[:3] == ("g5.xlarge", "us-east-1", 4)


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_supportability_json_and_history(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document()
    store.history_summary.return_value = {
        "observation_count": 2,
        "transitions": [
            {
                "az_id": "use1-az1",
                "from": "low",
                "to": "high",
                "observed_at": "2026-01-01T01:00:00+00:00",
            }
        ],
    }
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli,
        [
            "-o",
            "json",
            "capacity",
            "supportability",
            "-i",
            "g5.xlarge",
            "-r",
            "us-east-1",
            "--amount",
            "4",
            "--history",
        ],
    )

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["history"]["observation_count"] == 2
    assert document["history"]["transitions"][0]["to"] == "high"


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_supportability_disabled_table_is_a_normal_zero_exit(mock_get_store):
    store = MagicMock()
    store.current_document.side_effect = client_error("ResourceNotFoundException")
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli,
        ["capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1"],
    )

    assert result.exit_code == 0, result.output
    assert result.stderr.count("not enabled") == 1
    assert "historical.enabled=true" in result.stderr
    assert "historical.supportability.enabled=true" in result.stderr


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_supportability_disabled_json_is_one_document(mock_get_store):
    store = MagicMock()
    store.current_document.side_effect = client_error("ResourceNotFoundException")
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli,
        ["-o", "json", "capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1"],
    )

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["enabled"] is False
    assert document["state"] == "disabled"
    assert result.stderr.count("not enabled") == 1


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_check_enrich_supportability_adds_a_sibling(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document()
    mock_get_store.return_value = store
    checker = MagicMock()
    checker.estimate_capacity.return_value = [
        {"instance_type": "g5.xlarge", "region": "us-east-1", "capacity_type": "spot"}
    ]

    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli,
            [
                "-o",
                "json",
                "capacity",
                "check",
                "-i",
                "g5.xlarge",
                "-r",
                "us-east-1",
                "--enrich-supportability",
            ],
        )

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["supportability"]["snapshot_id"] == "snap1"
    assert document["estimates"][0]["capacity_type"] == "spot"
    assert "historical" not in document


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_supportability_table_history_and_empty_state(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document(scores={}, state="not_collected", coverage={})
    store.history_summary.return_value = {
        "observation_count": 2,
        "transitions": [
            {
                "az_id": "use1-az1",
                "from": "low",
                "to": "high",
                "observed_at": "2026-01-01T01:00:00+00:00",
            }
        ],
    }
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli,
        [
            "capacity",
            "supportability",
            "-i",
            "g5.xlarge",
            "-r",
            "us-east-1",
            "--history",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Supportability state: not_collected" in result.output
    assert "2 observations" in result.output
    assert "low -> high" in result.output
    assert "Point-in-time advisory" in result.output


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_supportability_read_failure_fails_the_command(mock_get_store):
    store = MagicMock()
    store.current_document.side_effect = ClientError(
        {"Error": {"Code": "InternalServerError", "Message": "boom"}}, "Query"
    )
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli,
        ["-o", "json", "capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1"],
    )

    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert "Failed to read Capacity Manager supportability" in result.stderr
    assert "boom" in result.stderr


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_check_enrich_supportability_table_branches(mock_get_store):
    checker = MagicMock()
    checker.estimate_capacity.return_value = []
    store = MagicMock()
    mock_get_store.return_value = store
    store.current_document.return_value = _document()
    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli,
            [
                "capacity",
                "check",
                "-i",
                "g5.xlarge",
                "-r",
                "us-east-1",
                "--enrich-supportability",
            ],
        )
    assert result.exit_code == 0, result.output
    assert "best observed AZ use1-az1 = high" in result.output

    store.current_document.return_value = _document(scores={}, state="not_collected", coverage={})
    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli,
            [
                "capacity",
                "check",
                "-i",
                "g5.xlarge",
                "-r",
                "us-east-1",
                "--enrich-supportability",
            ],
        )
    assert result.exit_code == 0, result.output
    assert "Supportability state: not_collected" in result.output


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_check_enrich_both_documents(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document()
    mock_get_store.return_value = store
    history_store = MagicMock()
    history_store.get_statistics.return_value = {
        "sample_count": 1,
        "metrics": {},
    }
    checker = MagicMock()
    checker.estimate_capacity.return_value = []

    with (
        patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker),
        patch(
            "cli.capacity.history.get_capacity_history_store",
            return_value=history_store,
        ),
    ):
        result = CliRunner().invoke(
            cli,
            [
                "-o",
                "json",
                "capacity",
                "check",
                "-i",
                "g5.xlarge",
                "-r",
                "us-east-1",
                "--enrich-historical",
                "--enrich-supportability",
            ],
        )

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["historical"]["sample_count"] == 1
    assert document["supportability"]["snapshot_id"] == "snap1"


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_check_enrich_supportability_table_disabled_returns_quietly(mock_get_store):
    checker = MagicMock()
    checker.estimate_capacity.return_value = []
    store = MagicMock()
    store.current_document.side_effect = client_error("ResourceNotFoundException")
    mock_get_store.return_value = store

    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli,
            [
                "capacity",
                "check",
                "-i",
                "g5.xlarge",
                "-r",
                "us-east-1",
                "--enrich-supportability",
            ],
        )

    assert result.exit_code == 0, result.output
    assert result.stderr.count("not enabled") == 1
    assert "Supportability" not in result.stdout


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_check_without_enrichment_has_no_supportability_key(mock_get_store):
    checker = MagicMock()
    checker.estimate_capacity.return_value = [
        {"instance_type": "g5.xlarge", "region": "us-east-1", "capacity_type": "spot"}
    ]
    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli,
            ["-o", "json", "capacity", "check", "-i", "g5.xlarge", "-r", "us-east-1"],
        )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [
        {"instance_type": "g5.xlarge", "region": "us-east-1", "capacity_type": "spot"}
    ]
    mock_get_store.assert_not_called()


_STABLE_KEYS = {
    "enabled",
    "market",
    "unit",
    "amount",
    "instance_type",
    "region",
    "collector",
    "snapshot_id",
    "scores",
    "coverage",
    "note",
    "state",
}


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_disabled_config_with_an_existing_table_is_disabled(mock_get_store, config_switch):
    config_switch.return_value = False
    result = CliRunner().invoke(
        cli,
        ["-o", "json", "capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1"],
    )

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["enabled"] is False
    assert document["state"] == "disabled"
    assert set(document) >= _STABLE_KEYS
    assert result.stderr.count("not enabled") == 1
    mock_get_store.assert_not_called()


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_enabled_config_before_first_collection_is_not_collected(mock_get_store, config_switch):
    config_switch.return_value = True
    store = MagicMock()
    store.current_document.return_value = _document(scores={}, state="not_collected", coverage={})
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli,
        ["-o", "json", "capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1"],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["state"] == "not_collected"
    assert store.current_document.call_args.kwargs["enabled"] is True
    assert "not enabled" not in result.stderr


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_disabled_config_in_check_json_warns_once(mock_get_store, config_switch):
    config_switch.return_value = False
    checker = MagicMock()
    checker.estimate_capacity.return_value = []
    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli,
            [
                "-o",
                "json",
                "capacity",
                "check",
                "-i",
                "g5.xlarge",
                "-r",
                "us-east-1",
                "--enrich-supportability",
            ],
        )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["supportability"]["state"] == "disabled"
    assert result.stderr.count("not enabled") == 1


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_store_construction_failure_fails_the_command(mock_get_store):
    mock_get_store.side_effect = NoCredentialsError()
    result = CliRunner().invoke(
        cli,
        ["-o", "json", "capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1"],
    )
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert "Failed to read Capacity Manager supportability" in result.stderr
    assert "Unable to locate credentials" in result.stderr


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_history_failure_fails_the_command(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document()
    store.history_summary.side_effect = ClientError(
        {"Error": {"Code": "InternalServerError", "Message": "history down"}}, "Query"
    )
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli,
        [
            "-o",
            "json",
            "capacity",
            "supportability",
            "-i",
            "g5.xlarge",
            "-r",
            "us-east-1",
            "--history",
        ],
    )
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert "Failed to read Capacity Manager supportability" in result.stderr
    assert "history down" in result.stderr


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_table_shows_collector_reason_counts_and_remediation(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document(
        scores={},
        state="scope_exceeds_budget",
        coverage={},
        collector={
            "status": "scope_exceeds_budget",
            "reason": "scope_exceeds_budget",
            "planned_calls": 9,
            "max_calls_per_hour": 8,
            "calls_last_hour": 5,
        },
        remediation="Narrow amounts.",
        configured_amounts=[1, 4],
    )
    mock_get_store.return_value = store
    result = CliRunner().invoke(
        cli, ["capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1"]
    )
    assert result.exit_code == 0, result.output
    assert "Supportability state: scope_exceeds_budget" in result.output
    assert "Collector reason: scope_exceeds_budget" in result.output
    assert "planned 9, cap 8 per hour, trailing-hour ledger 5" in result.output
    assert "Collected amounts: [1, 4]" in result.output
    assert "Narrow amounts." in result.output


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_check_without_enrichment_table_output_is_unchanged(mock_get_store):
    from cli.output import format_capacity_table

    estimates = [{"instance_type": "g5.xlarge", "region": "us-east-1", "capacity_type": "spot"}]
    checker = MagicMock()
    checker.estimate_capacity.return_value = estimates
    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli, ["capacity", "check", "-i", "g5.xlarge", "-r", "us-east-1"]
        )
    assert result.exit_code == 0, result.output
    assert result.stdout == format_capacity_table(estimates) + "\n"
    mock_get_store.assert_not_called()


def _collector_counters(**overrides):
    collector = {
        "status": "complete",
        "reason": None,
        "planned_calls": 13,
        "max_calls_per_hour": 40,
        "calls_made": 13,
        "calls_last_hour": 26,
    }
    collector.update(overrides)
    return collector


@pytest.mark.parametrize("state", ["stale", "amount_not_collected", "not_collected"])
@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_supportability_output_shows_cap_and_never_none(mock_get_store, state):
    store = MagicMock()
    store.current_document.return_value = _document(
        scores={},
        state=state,
        stale=state == "stale",
        coverage={},
        collector=_collector_counters(
            status="complete" if state == "stale" else "scope_exceeds_budget"
        ),
        configured_amounts=[1, 4],
    )
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli, ["capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1"]
    )

    assert result.exit_code == 0, result.output
    assert f"Supportability state: {state}" in result.output
    assert "planned 13, cap 40 per hour, trailing-hour ledger 26" in result.output
    assert "cap None" not in result.output


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_stale_enrichment_keeps_the_last_best_az(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document(
        state="stale",
        stale=True,
        coverage={"best_observed_az": "use1-az1", "best_observed_score": "high"},
        collector=_collector_counters(),
    )
    mock_get_store.return_value = store
    checker = MagicMock()
    checker.estimate_capacity.return_value = []

    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli,
            [
                "capacity",
                "check",
                "-i",
                "g5.xlarge",
                "-r",
                "us-east-1",
                "--enrich-supportability",
            ],
        )

    assert result.exit_code == 0, result.output
    assert "best observed AZ use1-az1 = high" in result.output
    assert "stale=True" in result.output


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_observed_without_a_best_az_still_prints_state(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document(
        scores={"use1-az1": {"state": "unsupported"}},
        state="observed",
        coverage={"best_observed_az": None, "best_observed_score": None},
        collector=_collector_counters(),
    )
    mock_get_store.return_value = store
    checker = MagicMock()
    checker.estimate_capacity.return_value = []

    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli,
            [
                "capacity",
                "check",
                "-i",
                "g5.xlarge",
                "-r",
                "us-east-1",
                "--enrich-supportability",
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Supportability state: observed" in result.output


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_check_without_enrichment_json_stdout_is_byte_identical(mock_get_store):
    estimates = [{"instance_type": "g5.xlarge", "region": "us-east-1", "capacity_type": "spot"}]
    checker = MagicMock()
    checker.estimate_capacity.return_value = estimates
    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli,
            ["-o", "json", "capacity", "check", "-i", "g5.xlarge", "-r", "us-east-1"],
        )

    assert result.exit_code == 0, result.output
    assert result.stdout == json.dumps(estimates, indent=2, allow_nan=False) + "\n"
    assert result.stderr == ""
    mock_get_store.assert_not_called()


@pytest.mark.parametrize("output", ["table", "json"])
@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_check_enrich_supportability_read_error_does_not_fail_check(mock_get_store, output):
    checker = MagicMock()
    checker.estimate_capacity.return_value = []
    store = MagicMock()
    store.current_document.side_effect = client_error("InternalServerError", message="boom")
    mock_get_store.return_value = store

    with patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker):
        result = CliRunner().invoke(
            cli,
            [
                *("-o", output, "capacity", "check", "-i", "g5.xlarge", "-r", "us-east-1"),
                "--enrich-supportability",
            ],
        )

    assert result.exit_code == 0, result.output
    assert "Supportability enrichment unavailable" in result.stderr
    assert "boom" in result.stderr
    if output == "json":
        assert json.loads(result.stdout)["supportability"]["state"] == "read_unavailable"
    else:
        assert "Supportability state" not in result.stdout


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_table_names_the_regions_whose_discovery_failed(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document(
        state="failed",
        collector={"status": "failed", "discovery_errors": {"us-west-2": "AuthFailure"}},
    )
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli, ["capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1"]
    )

    assert result.exit_code == 0, result.output
    assert "Region discovery failed: us-west-2 (AuthFailure)" in result.output


@patch("cli.capacity.supportability.get_capacity_supportability_store")
def test_supportability_table_history_shows_the_newest_ten_transitions(mock_get_store):
    store = MagicMock()
    store.current_document.return_value = _document()
    store.history_summary.return_value = {
        "observation_count": 13,
        "transitions": [
            {
                "az_id": "use1-az1",
                "from": "low",
                "to": "high",
                "observed_at": f"2026-01-01T{hour:02d}:00:00+00:00",
            }
            for hour in range(12)
        ],
    }
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli,
        ["capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1", "--history"],
    )

    assert result.exit_code == 0, result.output
    assert "12 transitions" in result.output
    shown = [line.split()[0] for line in result.output.splitlines() if "low -> high" in line]
    assert shown == [f"2026-01-01T{hour:02d}:00:00+00:00" for hour in range(2, 12)]


@patch("cli.capacity.supportability.boto3.resource")
def test_supportability_yaml_serializes_dynamodb_numbers(mock_resource):
    """The real store reads Decimal numbers, which yaml.safe_dump cannot represent."""
    status = {
        "status": "complete",
        "latest_complete_snapshot_id": "snap1",
        "planned_calls": Decimal("13"),
        "calls_made": Decimal("13"),
        "calls_last_hour": Decimal("26"),
        "max_calls_per_hour": Decimal("40"),
    }
    snapshot = {
        "snapshot_id": "snap1",
        "amount": Decimal("4"),
        "scores": {"use1-az1": {"state": "observed", "score": "high"}},
        "observed_at": "2026-01-01T00:00:00+00:00",
        "valid_until": "2026-01-01T02:00:00+00:00",
    }
    observation = {**snapshot, "ttl": Decimal("1775001600")}
    mock_resource.return_value.Table.return_value.query.side_effect = [
        {"Items": [status]},
        {"Items": [snapshot]},
        {"Items": [observation]},
    ]

    result = CliRunner().invoke(
        cli,
        [
            "-o",
            "yaml",
            "capacity",
            "supportability",
            "-i",
            "g5.xlarge",
            "-r",
            "us-east-1",
            "--amount",
            "4",
            "--history",
        ],
    )

    assert result.exit_code == 0, result.output
    document = yaml.safe_load(result.stdout)
    assert document["collector"]["calls_made"] == 13
    assert document["history"]["observation_count"] == 1
