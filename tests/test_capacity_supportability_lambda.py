"""Tests for the self-contained capacity-supportability collector Lambda."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from tests._lambda_imports import load_lambda_module


class FakeDynamoTable:
    """Small in-memory table supporting the collector's Query/conditional PutItem."""

    def __init__(self, items: list[dict[str, Any]] | None = None):
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        for item in items or []:
            self.items[(item["pk"], item["sk"])] = dict(item)
        self.puts: list[dict[str, Any]] = []

    @staticmethod
    def _condition_matches(expression: Any, item: dict[str, Any] | None) -> bool:
        if expression is None:
            return True
        data = expression.get_expression()
        operator = data["operator"]
        values = data["values"]
        if operator == "AND":
            return all(FakeDynamoTable._condition_matches(value, item) for value in values)
        if operator == "OR":
            return any(FakeDynamoTable._condition_matches(value, item) for value in values)
        if operator == "attribute_not_exists":
            key = values[0].name
            return item is None or key not in item
        if item is None:
            return False
        key = values[0].name
        expected = values[1]
        actual = item.get(key)
        if operator == "=":
            return actual == expected
        if operator == ">=":
            return actual >= expected
        if operator == "begins_with":
            return str(actual).startswith(str(expected))
        raise AssertionError(f"unsupported operator {operator}")

    def put_item(
        self,
        *,
        Item: dict[str, Any],
        ConditionExpression: Any = None,
        ExpressionAttributeValues: dict[str, Any] | None = None,
    ) -> None:
        existing = self.items.get((Item["pk"], Item["sk"]))
        if ConditionExpression is not None:
            if existing is not None and ExpressionAttributeValues:
                if existing.get("expires_at", "") >= ExpressionAttributeValues.get(":now", ""):
                    raise ClientError(
                        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "no"}},
                        "PutItem",
                    )
            elif existing is not None and not self._condition_matches(
                ConditionExpression, existing
            ):
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException", "Message": "no"}},
                    "PutItem",
                )
        self.items[(Item["pk"], Item["sk"])] = dict(Item)
        self.puts.append(dict(Item))

    def query(self, **kwargs: Any) -> dict[str, Any]:
        expression = kwargs.get("KeyConditionExpression")
        items = [
            dict(item) for item in self.items.values() if self._condition_matches(expression, item)
        ]
        items.sort(key=lambda item: item["sk"], reverse=not kwargs.get("ScanIndexForward", True))
        return {"Items": items}


class FakeEc2:
    def __init__(
        self,
        *,
        scores: dict[tuple[str, str], str] | None = None,
        enabled: bool = True,
        az_ids: list[str] | None = None,
        omit: set[tuple[str, str]] | None = None,
        fail_code: str | None = None,
        malformed: bool = False,
        sdk_too_old: bool = False,
    ):
        self.scores = scores or {}
        self.enabled = enabled
        self.az_ids = az_ids if az_ids is not None else ["use1-az1", "use1-az2"]
        self.omit = omit or set()
        self.fail_code = fail_code
        self.malformed = malformed
        self.calls: list[tuple[str, dict[str, Any]]] = []
        if sdk_too_old:
            self.get_capacity_manager_supportability_scores = None
            self.get_capacity_manager_attributes = None

    def describe_regions(self, **kwargs: Any) -> dict[str, Any]:
        region = kwargs["RegionNames"][0]
        return {"Regions": [{"RegionName": region, "OptInStatus": "opt-in-not-required"}]}

    def describe_availability_zones(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "AvailabilityZones": [
                {"ZoneId": az_id, "ZoneType": "availability-zone", "State": "available"}
                for az_id in self.az_ids
            ]
        }

    def get_capacity_manager_attributes(self) -> dict[str, Any]:
        self.calls.append(("attributes", {}))
        if self.fail_code:
            raise ClientError(
                {"Error": {"Code": self.fail_code, "Message": "no"}}, "GetCapacityManagerAttributes"
            )
        return {
            "CapacityManagerStatus": "enabled" if self.enabled else "disabled",
            "OrganizationsAccess": False,
        }

    def get_capacity_manager_supportability_scores(self, **request: Any) -> dict[str, Any]:
        self.calls.append(("scores", request))
        if self.fail_code:
            raise ClientError(
                {"Error": {"Code": self.fail_code, "Message": "no"}},
                "GetCapacityManagerSupportabilityScores",
            )
        if self.malformed:
            return {"ResponseMetadata": {"RequestId": "req-1"}}
        entries = []
        for az_id in request["CapacityAvailabilityZoneIds"]:
            for instance_type in request["InstanceTypes"]:
                key = (az_id, instance_type)
                if key in self.omit:
                    continue
                entries.append(
                    {
                        "AvailabilityZoneId": az_id,
                        "InstanceType": instance_type,
                        "Score": self.scores.get(key, "medium"),
                    }
                )
        return {
            "AggregateScore": "high",
            "CapacityManagerSupportabilityScores": entries,
            "ResponseMetadata": {"RequestId": "req-1"},
        }


@pytest.fixture
def collector(monkeypatch):
    monkeypatch.setenv("CAPACITY_HISTORY_TABLE_NAME", "gco-capacity-history")
    monkeypatch.setenv("HOME_REGION", "us-east-2")
    monkeypatch.setenv("COLLECTION_REGIONS", "us-east-1")
    monkeypatch.setenv("WATCH_INSTANCE_TYPES", "g5.xlarge,p5.48xlarge")
    monkeypatch.setenv("AMOUNTS", "1,4")
    monkeypatch.setenv("MAX_CALLS_PER_HOUR", "40")
    monkeypatch.setenv("POLL_INTERVAL_MINUTES", "60")
    monkeypatch.setenv("RETENTION_DAYS", "7")
    return load_lambda_module("capacity-supportability")


def _run(collector, table, client, now=None):
    return collector.run(
        {},
        table=table,
        ec2_factory=lambda region: client,
        now=now or datetime(2026, 1, 1, tzinfo=UTC),
    )


def _items(table, prefix):
    return [item for (pk, _sk), item in table.items.items() if pk.startswith(prefix)]


class OldEc2:
    """Runtime without the Capacity Manager supportability methods."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def describe_regions(self, **kwargs: Any) -> dict[str, Any]:
        return {"Regions": []}

    def describe_availability_zones(self, **kwargs: Any) -> dict[str, Any]:
        return {"AvailabilityZones": []}


class TestCollector:
    def test_complete_run_writes_observations_candidates_and_pointer(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2()
        result = _run(collector, table, client)

        assert result["status"] == "complete"
        observations = _items(table, "_supportability-obs#")
        candidates = _items(table, "_supportability#")
        assert len(observations) == 4
        assert len(candidates) == 4
        assert all("instance_type" not in item for item in observations + candidates)
        assert all("AggregateScore" not in item for item in observations)
        assert all(
            item["scored_instance_type"] in {"g5.xlarge", "p5.48xlarge"} for item in candidates
        )
        assert all(item["market"] == "on-demand" for item in candidates)
        status = table.items[("_supportability-status", "latest")]
        assert status["status"] == "complete"
        assert status["latest_complete_snapshot_id"] == result["snapshot_id"]
        assert status["organizations_access"] is False
        assert status["planned_calls"] == 3
        assert status["calls_last_hour"] == 3
        assert client.calls[0][0] == "attributes"
        assert len([call for call in client.calls if call[0] == "scores"]) == 2
        assert ("_supportability-lock", "active") in table.items

    def test_duplicate_delivery_makes_no_additional_calls(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2()
        _run(collector, table, client)
        calls = len(client.calls)
        result = _run(collector, table, client)
        assert result["status"] == "duplicate_delivery"
        assert len(client.calls) == calls

    def test_expired_lock_can_be_taken_over(self, collector):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-lock",
                    "sk": "active",
                    "expires_at": (now - timedelta(minutes=1)).isoformat(),
                    "ttl": int((now + timedelta(hours=1)).timestamp()),
                }
            ]
        )
        result = _run(collector, table, FakeEc2(), now)
        assert result["status"] == "complete"

    def test_over_budget_plan_makes_zero_capacity_manager_calls(self, collector):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        attempts = [(now - timedelta(minutes=1)).isoformat() for _ in range(40)]
        table = FakeDynamoTable(
            [{"pk": "_supportability-ledger", "sk": "current", "attempts": attempts}]
        )
        client = FakeEc2()
        result = _run(collector, table, client, now)
        assert result["status"] == "scope_exceeds_budget"
        assert result["planned_calls"] == 3
        assert client.calls == []
        status = table.items[("_supportability-status", "latest")]
        assert status["status"] == "scope_exceeds_budget"
        assert status["max_calls_per_hour"] == 40

    def test_four_amount_boundary_uses_25_calls(self, collector, monkeypatch):
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", ",".join(f"type{i}" for i in range(81)))
        monkeypatch.setenv("AMOUNTS", "1,2,4,8")
        now = datetime(2026, 1, 1, tzinfo=UTC)
        attempts = [(now - timedelta(minutes=1)).isoformat() for _ in range(24)]
        table = FakeDynamoTable(
            [{"pk": "_supportability-ledger", "sk": "current", "attempts": attempts}]
        )
        client = FakeEc2(az_ids=[f"use1-az{i}" for i in range(6)])
        result = _run(collector, table, client, now)
        assert result["status"] == "scope_exceeds_budget"
        assert result["planned_calls"] == 25
        assert client.calls == []

    def test_missing_combinations_are_complete_markers(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2(omit={("use1-az1", "g5.xlarge")})
        result = _run(collector, table, client)
        assert result["status"] == "complete"
        assert result["response_partial_count"] == 2
        candidate = next(
            item
            for item in _items(table, "_supportability#")
            if item["scored_instance_type"] == "g5.xlarge"
        )
        assert candidate["scores"]["use1-az1"] == {"state": "missing_from_response"}

    def test_unknown_service_value_is_preserved(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2(scores={("use1-az1", "g5.xlarge"): "future-band"})
        _run(collector, table, client)
        candidate = next(
            item
            for item in _items(table, "_supportability#")
            if item["scored_instance_type"] == "g5.xlarge"
        )
        assert candidate["scores"]["use1-az1"] == {
            "state": "unknown_service_value",
            "raw_service_value": "future-band",
        }

    def test_failed_call_preserves_prior_complete_pointer(self, collector):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": "complete",
                    "latest_complete_snapshot_id": "old",
                    "latest_complete_at": "2025-12-31T00:00:00+00:00",
                }
            ]
        )
        client = FakeEc2(fail_code="RequestLimitExceeded")
        result = _run(collector, table, client, now)
        assert result["status"] == "throttled"
        status = table.items[("_supportability-status", "latest")]
        assert status["status"] == "throttled"
        assert status["latest_complete_snapshot_id"] == "old"
        assert _items(table, "_supportability-obs#") == []

    def test_sdk_too_old_makes_no_capacity_manager_call(self, collector):
        table = FakeDynamoTable()
        client = OldEc2()
        result = _run(collector, table, client)
        assert result["status"] == "sdk_too_old"
        assert client.calls == []
        assert table.items[("_supportability-status", "latest")]["status"] == "sdk_too_old"

    def test_not_enabled_makes_no_scoring_call(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2(enabled=False)
        result = _run(collector, table, client)
        assert result["status"] == "not_enabled"
        assert [call[0] for call in client.calls] == ["attributes"]
        assert "dormant_until" in table.items[("_supportability-status", "latest")]

    def test_malformed_response_raises_for_dlq_visibility(self, collector):
        table = FakeDynamoTable()
        with pytest.raises(ValueError, match="malformed"):
            _run(collector, table, FakeEc2(malformed=True))

    def test_iam_denial_becomes_dormant(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2(fail_code="AccessDenied")
        result = _run(collector, table, client)
        assert result["status"] == "iam_access_denied"
        assert "dormant_until" in table.items[("_supportability-status", "latest")]

    def test_dry_run_recovery_resumes(self, collector):
        now = datetime(2026, 1, 2, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": "denied_or_not_entitled",
                    "dormant_until": (now + timedelta(hours=1)).isoformat(),
                }
            ]
        )
        client = FakeEc2()

        def dry_run(**request):
            raise ClientError(
                {"Error": {"Code": "DryRunOperation", "Message": "would succeed"}},
                "GetCapacityManagerSupportabilityScores",
            )

        client.get_capacity_manager_supportability_scores = dry_run
        result = _run(collector, table, client, now)
        assert result["status"] == "recovered"
        assert table.items[("_supportability-status", "latest")]["status"] == "ready"
