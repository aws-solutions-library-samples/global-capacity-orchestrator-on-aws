"""The On-Demand estimate's launch outcomes: `CapacityChecker` sums the capacity
poller's CloudTrail launch counts over the last two hours of history, and the
verdict they decide (refused with no launch: low; launched with no refusal: high)
comes before the market signals and is named as the estimate's source.

`cli/capacity/checker.py` reads the capacity-history table in one query through
the checker's own session, at the table `cli/capacity/history.py` resolves the
way the store does. Every session and table here is a fake.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cli.capacity import history as history_module
from cli.capacity.checker import LAUNCH_OUTCOME_HOURS, CapacityChecker
from cli.capacity.history import LAUNCH_OUTCOME_FIELDS
from cli.capacity.models import InstanceTypeInfo
from tests._aws import client_error

ZEROS = dict.fromkeys(LAUNCH_OUTCOME_FIELDS, 0)


@pytest.fixture(autouse=True)
def _history_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPACITY_HISTORY_TABLE_NAME", "gco-capacity-history")
    monkeypatch.setenv("DYNAMODB_REGION", "us-east-2")
    monkeypatch.delenv("REGION", raising=False)


def _checker(
    items: list[Any] | None = None, *, error: Exception | None = None, response: Any = None
) -> tuple[CapacityChecker, MagicMock]:
    """A checker whose session's history table answers its query with ``items``."""
    config = SimpleNamespace(default_region="us-east-1")
    with patch("cli.capacity.checker.boto3.Session", return_value=MagicMock()):
        checker = CapacityChecker(config)  # type: ignore[arg-type]
    table = checker._session.resource.return_value.Table.return_value
    if error is not None:
        table.query.side_effect = error
    else:
        table.query.return_value = {"Items": items or []} if response is None else response
    return checker, table


def _snapshot(**counts: int) -> dict[str, Any]:
    """A snapshot the poller wrote after a complete CloudTrail read, as DynamoDB returns it."""
    return {
        "pk": "p5.48xlarge#us-east-1",
        "sk": "2026-12-16T12:00:00+00:00",
        "spot_price": Decimal("31.5"),
        **{field: Decimal(counts.get(field, 0)) for field in LAUNCH_OUTCOME_FIELDS},
    }


class TestRecentLaunchOutcomes:
    def test_the_windows_snapshots_are_summed_from_one_query(self) -> None:
        checker, table = _checker(
            [
                _snapshot(launch_failures_on_demand=2),
                _snapshot(launch_failures_on_demand=1, launches_spot=3),
                # Written while the Region's CloudTrail read failed: no launch fields.
                {"pk": "p5.48xlarge#us-east-1", "spot_price": Decimal("31.5")},
                "garbled",
            ]
        )
        before = datetime.now(UTC)
        outcomes = checker.get_recent_launch_outcomes("p5.48xlarge", "us-east-1")
        after = datetime.now(UTC)

        assert outcomes == {**ZEROS, "launch_failures_on_demand": 3, "launches_spot": 3}
        checker._session.resource.assert_called_once_with("dynamodb", region_name="us-east-2")
        checker._session.resource.return_value.Table.assert_called_once_with("gco-capacity-history")
        (call,) = table.query.call_args_list
        equals, newer = call.kwargs["KeyConditionExpression"].get_expression()["values"]
        assert equals.get_expression()["values"][1] == "p5.48xlarge#us-east-1"
        cutoff = datetime.fromisoformat(newer.get_expression()["values"][1])
        window = timedelta(hours=LAUNCH_OUTCOME_HOURS)
        assert before - window <= cutoff <= after - window
        assert LAUNCH_OUTCOME_HOURS == 2

    def test_none_when_no_snapshot_carries_them(self) -> None:
        checker, _table = _checker([{"pk": "p5.48xlarge#us-east-1", "spot_price": Decimal(1)}])
        assert checker.get_recent_launch_outcomes("p5.48xlarge", "us-east-1") is None

    def test_none_when_the_history_cannot_be_read(self) -> None:
        missing = client_error("ResourceNotFoundException", operation="Query")
        checker, _table = _checker(error=missing)
        assert checker.get_recent_launch_outcomes("p5.48xlarge", "us-east-1") is None

    def test_none_for_an_answer_that_is_not_a_page(self) -> None:
        checker, _table = _checker(response="garbled")
        assert checker.get_recent_launch_outcomes("p5.48xlarge", "us-east-1") is None


class TestLaunchOutcomeAssessment:
    @pytest.mark.parametrize(
        "outcomes",
        [
            None,
            {},
            ZEROS,
            # Both outcomes, or Spot only, say nothing about On-Demand on their own.
            {**ZEROS, "launch_failures_on_demand": 1, "launches_on_demand": 1},
            {**ZEROS, "launch_failures_spot": 4, "launches_spot": 2},
        ],
    )
    def test_no_verdict(self, outcomes: dict[str, int] | None) -> None:
        assert CapacityChecker._launch_outcome_assessment("p5.48xlarge", outcomes) is None

    def test_refused_with_no_launch_is_low(self) -> None:
        assessment = CapacityChecker._launch_outcome_assessment(
            "p5.48xlarge", {**ZEROS, "launch_failures_on_demand": 3}
        )
        assert assessment is not None
        availability, confidence, recommendation = assessment
        assert (availability, confidence) == ("low", 0.85)
        assert "in the last 2 hours" in recommendation
        assert "EC2 refused 3 instance pool(s) for lack of capacity and launched none" in (
            recommendation
        )

    def test_launched_with_no_refusal_is_high(self) -> None:
        assessment = CapacityChecker._launch_outcome_assessment(
            "p5.48xlarge", {**ZEROS, "launches_on_demand": 2, "launch_failures_spot": 5}
        )
        assert assessment is not None
        availability, confidence, recommendation = assessment
        assert (availability, confidence) == ("high", 0.85)
        assert "launched 2 instance(s) in this account" in recommendation


class TestOnDemandEstimateSource:
    """The estimate names the source of its verdict in ``details["availability_source"]``."""

    def _estimate(self, checker: CapacityChecker) -> Any:
        info = InstanceTypeInfo("p5.48xlarge", 192, 2048, 8, "H100", 640)
        with (
            patch.object(checker, "get_on_demand_price", return_value=55.04),
            patch.object(checker, "check_instance_available_in_region", return_value=True),
            patch.object(checker, "get_az_coverage", return_value=1.0),
        ):
            return checker._estimate_on_demand_capacity(
                "p5.48xlarge",
                "us-east-1",
                info,
                spot_placement_scores={"regional": 9},
                spot_prices=[],
            )

    def test_the_accounts_own_launches_decide_first(self) -> None:
        # The market signals alone (a Spot score of 9, every zone) say high.
        checker, _table = _checker([_snapshot(launch_failures_on_demand=2)])
        estimate = self._estimate(checker)

        assert estimate.availability == "low"
        assert estimate.details["availability_source"] == "launch_outcomes"
        assert estimate.details["launch_outcomes"] == {
            "hours": 2,
            **ZEROS,
            "launch_failures_on_demand": 2,
        }
        assert "in this account" in estimate.recommendation
        assert "Price: $55.0400/hr." in estimate.recommendation

    def test_without_launch_outcomes_the_market_signals_decide(self) -> None:
        checker, _table = _checker([])
        estimate = self._estimate(checker)

        assert estimate.availability == "high"
        assert estimate.details["availability_source"] == "market_signals"
        assert "launch_outcomes" not in estimate.details

    def test_outcomes_that_decide_nothing_are_still_reported(self) -> None:
        checker, _table = _checker([_snapshot(launch_failures_on_demand=1, launches_on_demand=2)])
        estimate = self._estimate(checker)

        assert estimate.details["availability_source"] == "market_signals"
        assert estimate.details["launch_outcomes"]["launches_on_demand"] == 2


class TestHistoryTableLocation:
    def test_the_environment_names_the_table_and_its_region(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert history_module.history_table_location() == ("gco-capacity-history", "us-east-2")
        monkeypatch.delenv("DYNAMODB_REGION")
        monkeypatch.setenv("REGION", "eu-west-1")
        assert history_module.history_table_location()[1] == "eu-west-1"

    def test_otherwise_the_configured_project_and_global_region(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CAPACITY_HISTORY_TABLE_NAME")
        monkeypatch.delenv("DYNAMODB_REGION")
        monkeypatch.setattr(
            history_module, "_resolve_default_table_name", lambda: "team-capacity-history"
        )
        monkeypatch.setattr(history_module, "_resolve_global_region", lambda: "ap-northeast-1")
        assert history_module.history_table_location() == (
            "team-capacity-history",
            "ap-northeast-1",
        )
