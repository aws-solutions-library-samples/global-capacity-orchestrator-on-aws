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

    def test_plan_guards_and_helper_edges(self, collector):
        assert collector._utc_now().tzinfo is not None
        assert collector._parse_iso("bad") is None
        assert collector._parse_iso("2026-01-01T00:00:00").tzinfo is not None
        assert collector._parse_iso("") is None
        with pytest.raises(ValueError, match="at most 10"):
            collector.build_plan(
                instance_types=["g5.xlarge"],
                az_ids_by_region={"us-east-1": [f"az-{i}" for i in range(11)]},
                amounts=[1],
            )
        assert (
            collector.build_plan(
                instance_types=[], az_ids_by_region={"us-east-1": []}, amounts=[1]
            )["planned_calls"]
            == 1
        )
        assert (
            collector.build_plan(
                instance_types=["g5.xlarge"],
                az_ids_by_region={"us-east-1": []},
                amounts=[1],
            )["requests"]
            == []
        )

    def test_ledger_ignores_bad_timestamps_and_query_paginates(self, collector):
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-ledger",
                    "sk": "current",
                    "attempts": ["bad", "2026-01-01T00:00:00+00:00"],
                }
            ]
        )
        assert len(collector._read_ledger(table)) == 1

        class Paged(FakeDynamoTable):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def query(self, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {"Items": [{"pk": "a"}], "LastEvaluatedKey": {"pk": "a"}}
                return {"Items": [{"pk": "b"}]}

        paged = Paged()
        assert collector._query(paged) == [{"pk": "a"}, {"pk": "b"}]
        assert paged.calls == 2

    def test_lock_reraises_non_conditional_errors(self, collector):
        class Failing(FakeDynamoTable):
            def put_item(self, **kwargs):
                raise ClientError({"Error": {"Code": "Throttling", "Message": "no"}}, "PutItem")

        with pytest.raises(ClientError):
            collector._acquire_lock(Failing(), datetime(2026, 1, 1, tzinfo=UTC), "run")

    def test_region_opt_in_failure_and_skip(self, collector):
        class Regions:
            def __init__(self, mode):
                self.mode = mode

            def describe_regions(self, **kwargs):
                if self.mode == "error":
                    raise RuntimeError("no")
                return {"Regions": [{"RegionName": "us-east-1", "OptInStatus": "not-opted-in"}]}

            def describe_availability_zones(self, **kwargs):
                return {"AvailabilityZones": []}

        assert collector._region_is_opted_in(Regions("error"), "us-east-1") == (
            True,
            "describe_regions_failed:RuntimeError",
        )
        assert collector._region_is_opted_in(Regions("skip"), "us-east-1") == (
            False,
            "not-opted-in",
        )
        assert collector._discover_azs(Regions("skip"), "us-east-1") == ([], "not-opted-in")

    def test_skipped_region_note_is_recorded(self, collector, monkeypatch):
        class OptedOut(FakeEc2):
            def describe_regions(self, **kwargs):
                return {"Regions": [{"RegionName": "us-east-1", "OptInStatus": "not-opted-in"}]}

        monkeypatch.setenv("COLLECTION_REGIONS", "us-east-1")
        table = FakeDynamoTable()
        result = _run(collector, table, OptedOut())
        assert result["status"] == "complete"
        assert table.items[("_supportability-status", "latest")]["regions_skipped"] == {
            "us-east-1": "not-opted-in"
        }

    def test_attributes_http_429_is_throttled(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2()
        client.get_capacity_manager_attributes = lambda: (_ for _ in ()).throw(
            ClientError(
                {
                    "Error": {"Code": "Unknown", "Message": "no"},
                    "ResponseMetadata": {"HTTPStatusCode": 429},
                },
                "GetCapacityManagerAttributes",
            )
        )
        result = _run(collector, table, client)
        assert result["status"] == "throttled"

    def test_unknown_attributes_error_is_denied_or_not_entitled(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2()
        client.get_capacity_manager_attributes = lambda: (_ for _ in ()).throw(
            ClientError({"Error": {"Code": "NewError", "Message": "no"}}, "Get")
        )
        result = _run(collector, table, client)
        assert result["status"] == "denied_or_not_entitled"
        assert "dormant_until" in table.items[("_supportability-status", "latest")]

    def test_mid_run_budget_stop_does_not_advance_pointer(self, collector, monkeypatch):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": "complete",
                    "latest_complete_snapshot_id": "old",
                }
            ]
        )
        original = collector._trailing_attempts
        calls = {"n": 0}

        def fake_attempts(attempts, current):
            calls["n"] += 1
            if calls["n"] == 1:
                return []
            if calls["n"] == 2:
                return []
            return [now] * 40

        monkeypatch.setattr(collector, "_trailing_attempts", fake_attempts)
        result = _run(collector, table, FakeEc2(), now)
        assert result["status"] == "over_budget"
        assert (
            table.items[("_supportability-status", "latest")]["latest_complete_snapshot_id"]
            == "old"
        )
        monkeypatch.setattr(collector, "_trailing_attempts", original)

    def test_scoring_denial_sets_dormant(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2()

        def deny_scores(**request):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "Scores")

        client.get_capacity_manager_supportability_scores = deny_scores
        result = _run(collector, table, client)
        assert result["status"] == "iam_access_denied"
        assert "dormant_until" in table.items[("_supportability-status", "latest")]

    def test_scoring_throttle_after_attributes_is_not_dormant(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2()

        def throttle_scores(**request):
            raise ClientError(
                {"Error": {"Code": "RequestLimitExceeded", "Message": "no"}}, "Scores"
            )

        client.get_capacity_manager_supportability_scores = throttle_scores
        result = _run(collector, table, client)
        assert result["status"] == "throttled"
        assert "dormant_until" not in table.items[("_supportability-status", "latest")]

    def test_sdk_recovery_branches(self, collector):
        now = datetime(2026, 1, 2, tzinfo=UTC)
        for capability, expected in ((False, "sdk_too_old"), (True, "sdk_recovered")):
            table = FakeDynamoTable(
                [
                    {
                        "pk": "_supportability-status",
                        "sk": "latest",
                        "status": "sdk_too_old",
                        "dormant_until": (now + timedelta(hours=1)).isoformat(),
                    }
                ]
            )
            client = FakeEc2() if capability else OldEc2()
            result = _run(collector, table, client, now)
            assert result["status"] == expected

    def test_not_enabled_recovery_branches(self, collector):
        now = datetime(2026, 1, 2, tzinfo=UTC)
        base = {
            "pk": "_supportability-status",
            "sk": "latest",
            "status": "not_enabled",
            "dormant_until": (now + timedelta(hours=1)).isoformat(),
        }
        table = FakeDynamoTable([base])
        result = _run(collector, table, FakeEc2(enabled=True), now)
        assert result["status"] == "recovered"

        table = FakeDynamoTable([dict(base)])
        result = _run(collector, table, FakeEc2(enabled=False), now)
        assert result["status"] == "not_enabled"

        table = FakeDynamoTable([dict(base)])
        client = FakeEc2()
        client.get_capacity_manager_attributes = lambda: (_ for _ in ()).throw(
            ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "Get")
        )
        result = _run(collector, table, client, now)
        assert result["status"] == "iam_access_denied"

    def test_denial_recovery_still_denied_and_plain_dry_run(self, collector):
        now = datetime(2026, 1, 2, tzinfo=UTC)
        base = {
            "pk": "_supportability-status",
            "sk": "latest",
            "status": "denied_or_not_entitled",
            "dormant_until": (now + timedelta(hours=1)).isoformat(),
        }
        table = FakeDynamoTable([dict(base)])
        client = FakeEc2()

        def denied(**request):
            raise ClientError({"Error": {"Code": "NewError", "Message": "no"}}, "Scores")

        client.get_capacity_manager_supportability_scores = denied
        result = _run(collector, table, client, now)
        assert result["status"] == "denied_or_not_entitled"

        table = FakeDynamoTable([dict(base)])
        result = _run(collector, table, FakeEc2(), now)
        assert result["status"] == "recovered"

    def test_lambda_handler_success_and_failure(self, collector, monkeypatch):
        calls = {"run": 0, "status": 0}

        class Resource:
            def __init__(self, *args, **kwargs):
                pass

            def Table(self, name):
                return FakeDynamoTable()

        class Client:
            def get_capacity_manager_supportability_scores(self, **kwargs):
                pass

            def get_capacity_manager_attributes(self):
                return {"CapacityManagerStatus": "enabled"}

            def describe_regions(self, **kwargs):
                return {"Regions": []}

            def describe_availability_zones(self, **kwargs):
                return {"AvailabilityZones": []}

        monkeypatch.setattr(collector.boto3, "resource", lambda *a, **k: Resource())
        monkeypatch.setattr(collector.boto3, "client", lambda *a, **k: Client())

        def fake_run(event, *, table, ec2_factory):
            calls["run"] += 1
            ec2_factory("us-east-1")
            ec2_factory("us-east-1")
            return {"status": "complete"}

        monkeypatch.setattr(collector, "run", fake_run)
        assert collector.lambda_handler({}, None) == {"status": "complete"}
        assert calls["run"] == 1

        def failing_run(event, *, table, ec2_factory):
            raise RuntimeError("boom")

        monkeypatch.setattr(collector, "run", failing_run)
        with pytest.raises(RuntimeError, match="boom"):
            collector.lambda_handler({}, None)
