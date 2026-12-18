"""CLI tests for exact-amount Capacity Manager supportability reads."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from cli.main import cli
from tests._aws import client_error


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
    assert "not enabled" in result.stderr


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
    assert "not enabled" in result.stderr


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
def test_supportability_unavailable_is_a_valid_document(mock_get_store):
    store = MagicMock()
    store.current_document.side_effect = RuntimeError("boom")
    mock_get_store.return_value = store

    result = CliRunner().invoke(
        cli,
        ["-o", "json", "capacity", "supportability", "-i", "g5.xlarge", "-r", "us-east-1"],
    )

    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["enabled"] is False
    assert document["state"] == "unavailable"
    assert "boom" in document["message"]
    assert "Supportability read unavailable" in result.stderr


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
    assert "Supportability (amount 4): not_collected" in result.output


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
    assert "not enabled" in result.stderr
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
