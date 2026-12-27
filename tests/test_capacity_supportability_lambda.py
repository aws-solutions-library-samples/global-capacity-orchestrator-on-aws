"""Tests for the self-contained capacity-supportability collector Lambda."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from gco.config.config_loader import SUPPORTABILITY_DEFAULTS
from tests._aws import client_error
from tests._lambda_imports import load_lambda_module

SUPPORTABILITY_77 = SUPPORTABILITY_DEFAULTS["instance_types"]
WATCH_81 = [f"type{i}" for i in range(81)]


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
    ):
        self.scores = scores or {}
        self.enabled = enabled
        self.az_ids = az_ids if az_ids is not None else ["use1-az1", "use1-az2"]
        self.omit = omit or set()
        self.fail_code = fail_code
        self.malformed = malformed
        self.calls: list[tuple[str, dict[str, Any]]] = []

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
                    "dormant_until": (now - timedelta(hours=1)).isoformat(),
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

    def test_unknown_attributes_error_is_transient_failure(self, collector):
        table = FakeDynamoTable()
        client = FakeEc2()
        client.get_capacity_manager_attributes = lambda: (_ for _ in ()).throw(
            ClientError(
                {
                    "Error": {"Code": "InternalError", "Message": "service error"},
                    "ResponseMetadata": {"HTTPStatusCode": 500},
                },
                "Get",
            )
        )
        result = _run(collector, table, client)
        assert result["status"] == "failed"
        assert "dormant_until" not in table.items[("_supportability-status", "latest")]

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
                        "dormant_until": (now - timedelta(hours=1)).isoformat(),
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
            "dormant_until": (now - timedelta(hours=1)).isoformat(),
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
            "dormant_until": (now - timedelta(hours=1)).isoformat(),
        }
        table = FakeDynamoTable([dict(base)])
        client = FakeEc2()

        def denied(**request):
            raise ClientError({"Error": {"Code": "NotEntitled", "Message": "no"}}, "Scores")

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

        def fake_run(event, *, table, ec2_factory, _run_state):
            calls["run"] += 1
            ec2_factory("us-east-1")
            ec2_factory("us-east-1")
            return {"status": "complete"}

        monkeypatch.setattr(collector, "run", fake_run)
        assert collector.lambda_handler({}, None) == {"status": "complete"}
        assert calls["run"] == 1

        def failing_run(event, *, table, ec2_factory, _run_state):
            raise RuntimeError("boom")

        monkeypatch.setattr(collector, "run", failing_run)
        with pytest.raises(RuntimeError, match="boom"):
            collector.lambda_handler({}, None)


class _Stepper:
    """Clock that advances one second per reading, like real attempt timing."""

    def __init__(self, start: datetime, step: timedelta = timedelta(seconds=1)):
        self.current = start
        self.step = step

    def __call__(self) -> datetime:
        value = self.current
        self.current += self.step
        return value


def _ledger(table) -> list[datetime]:
    raw = table.items[("_supportability-ledger", "current")]["attempts"]
    return [datetime.fromisoformat(value) for value in raw]


class TestCallAccountingAndRecovery:
    def test_all_score_calls_use_the_home_region_client(self, collector, monkeypatch):
        monkeypatch.setenv("COLLECTION_REGIONS", "us-east-1,us-west-2")
        clients: dict[str, FakeEc2] = {}

        def factory(region: str) -> FakeEc2:
            return clients.setdefault(region, FakeEc2())

        table = FakeDynamoTable()
        result = collector.run(
            {}, table=table, ec2_factory=factory, now=datetime(2026, 1, 1, tzinfo=UTC)
        )
        assert result["status"] == "complete"
        assert set(clients) == {"us-east-2", "us-east-1", "us-west-2"}
        for region, client in clients.items():
            kinds = {kind for kind, _ in client.calls}
            if region == "us-east-2":
                assert kinds == {"attributes", "scores"}
                assert len([c for c in client.calls if c[0] == "scores"]) == 4
            else:
                assert kinds == set()
        scored_regions = {item["region"] for item in _items(table, "_supportability#")}
        assert scored_regions == {"us-east-1", "us-west-2"}

    def test_ledger_stamps_each_attempt_with_its_own_time(self, collector):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        stepper = _Stepper(start, timedelta(minutes=1))
        result = collector.run(
            {}, table=table, ec2_factory=lambda r: FakeEc2(), now=start, clock=stepper
        )
        assert result["status"] == "complete"
        stamps = _ledger(table)
        assert len(stamps) == 3
        assert len(set(stamps)) == 3
        assert stamps == sorted(stamps)
        assert stamps[-1] - stamps[0] >= timedelta(minutes=2)

    def test_consecutive_runs_alternate_run_and_refuse(self, collector, monkeypatch):
        monkeypatch.setenv("AMOUNTS", "1,2,3,4")
        monkeypatch.setenv("MAX_CALLS_PER_HOUR", "8")  # plan is 5 calls
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        outcomes = []
        for minutes in (0, 30, 61, 91, 122):
            at = start + timedelta(minutes=minutes)
            # Lock from the previous run has expired by the next cadence.
            result = collector.run(
                {},
                table=table,
                ec2_factory=lambda r: FakeEc2(),
                now=at,
                clock=_Stepper(at),
            )
            outcomes.append(result["status"])
        assert outcomes == [
            "complete",
            "scope_exceeds_budget",
            "complete",
            "scope_exceeds_budget",
            "complete",
        ]

    def test_attempts_expire_per_attempt_not_per_run(self, collector, monkeypatch):
        monkeypatch.setenv("AMOUNTS", "1,2,3,4")
        monkeypatch.setenv("MAX_CALLS_PER_HOUR", "8")
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        collector.run(
            {}, table=table, ec2_factory=lambda r: FakeEc2(), now=start, clock=_Stepper(start)
        )
        # One hour and one second later only the first attempt (stamped one
        # second after the start) has aged out, so four of the five stay in the
        # window and the plan of five is refused.
        at = start + timedelta(minutes=60, seconds=1)
        result = collector.run(
            {}, table=table, ec2_factory=lambda r: FakeEc2(), now=at, clock=_Stepper(at)
        )
        assert result["status"] == "scope_exceeds_budget"
        assert result["calls_last_hour"] == 4

    @pytest.mark.parametrize(
        ("age_minutes", "expected"), [(60, "complete"), (59, "scope_exceeds_budget")]
    )
    def test_ledger_boundary_is_strictly_older_than_one_hour(
        self, collector, monkeypatch, age_minutes, expected
    ):
        monkeypatch.setenv("MAX_CALLS_PER_HOUR", "3")
        now = datetime(2026, 1, 1, tzinfo=UTC)
        stamp = (now - timedelta(minutes=age_minutes)).isoformat()
        table = FakeDynamoTable(
            [{"pk": "_supportability-ledger", "sk": "current", "attempts": [stamp]}]
        )
        assert _run(collector, table, FakeEc2(), now)["status"] == expected

    def test_calls_made_counts_this_run_and_last_hour_the_trailing_total(self, collector):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        for minutes in (0, 10):
            at = start + timedelta(minutes=minutes)
            collector.run(
                {},
                table=table,
                ec2_factory=lambda r: FakeEc2(),
                now=at + timedelta(minutes=minutes),
                clock=_Stepper(at),
            )
            # A later run needs the lock released; expire it between runs.
            table.items.pop(("_supportability-lock", "active"), None)
        status = table.items[("_supportability-status", "latest")]
        assert status["calls_made"] == 3
        assert status["calls_last_hour"] == 6

    def test_lock_loser_leaves_status_pointer_and_dormancy_alone(self, collector):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        dormant = (now + timedelta(hours=5)).isoformat()
        winner_status = {
            "pk": "_supportability-status",
            "sk": "latest",
            "status": "complete",
            "latest_complete_snapshot_id": "snap-1",
            "dormant_until": dormant,
        }
        table = FakeDynamoTable(
            [
                dict(winner_status),
                {
                    "pk": "_supportability-lock",
                    "sk": "active",
                    "owner": "other",
                    "expires_at": (now + timedelta(minutes=5)).isoformat(),
                },
            ]
        )
        client = FakeEc2()
        result = _run(collector, table, client, now)
        assert result["status"] == "duplicate_delivery"
        assert client.calls == []
        assert table.items[("_supportability-status", "latest")] == winner_status
        note = table.items[("_supportability-status", "duplicate_delivery")]
        assert note["last_duplicate_delivery_at"] == now.isoformat()

    @pytest.mark.parametrize(
        ("code", "status", "dormant"),
        [
            ("Throttling", "throttled", False),
            ("AccessDenied", "iam_access_denied", True),
            ("SomethingElse", "failed", False),
            ("InternalError", "failed", False),
        ],
    )
    def test_recovery_failures_use_the_run_classification(self, collector, code, status, dormant):
        now = datetime(2026, 1, 2, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": "denied_or_not_entitled",
                    "dormant_until": (now - timedelta(hours=1)).isoformat(),
                }
            ]
        )
        client = FakeEc2(fail_code=code)
        result = _run(collector, table, client, now)
        assert result["status"] == status
        item = table.items[("_supportability-status", "latest")]
        assert item["status"] == status
        assert ("dormant_until" in item) is dormant

    def test_recovery_probe_pair_comes_from_home_region_and_plan(self, collector):
        now = datetime(2026, 1, 2, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": "denied_or_not_entitled",
                    "dormant_until": (now - timedelta(hours=1)).isoformat(),
                }
            ]
        )
        client = FakeEc2(az_ids=["use2-az9", "use2-az3"])
        seen: list[dict[str, Any]] = []
        original = client.get_capacity_manager_supportability_scores

        def probe(**request):
            seen.append(request)
            return original(**request)

        client.get_capacity_manager_supportability_scores = probe
        result = _run(collector, table, client, now)
        assert result["status"] == "recovered"
        assert seen[0]["CapacityAvailabilityZoneIds"] == ["use2-az3"]
        assert seen[0]["InstanceTypes"] == ["g5.xlarge"]
        assert seen[0]["CapacityAmount"] == 1
        assert seen[0]["DryRun"] is True
        assert len(_ledger(table)) == 2

    def test_recovery_without_az_or_types_probes_attributes_only(self, collector, monkeypatch):
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", "")
        now = datetime(2026, 1, 2, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": "failed",
                    "dormant_until": (now - timedelta(hours=1)).isoformat(),
                }
            ]
        )
        client = FakeEc2()
        assert _run(collector, table, client, now)["status"] == "recovered"
        assert [kind for kind, _ in client.calls] == ["attributes"]

    def test_recovery_az_discovery_error_fails_without_dormancy(self, collector):
        now = datetime(2026, 1, 2, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": "failed",
                    "dormant_until": (now - timedelta(hours=1)).isoformat(),
                }
            ]
        )
        client = FakeEc2()

        def boom(**kwargs):
            raise ClientError({"Error": {"Code": "Throttling", "Message": "x"}}, "Describe")

        client.describe_availability_zones = boom
        result = _run(collector, table, client, now)
        assert result["discovery_errors"] == {"us-east-2": "Throttling"}
        item = table.items[("_supportability-status", "latest")]
        assert item["status"] == "failed"
        assert "dormant_until" not in item
        assert client.calls == []


class TestStatusCountersAndCadence:
    """Status counters, recovery proof, and cadence controls."""

    def _succeed_once(self, collector, table, start, client=None):
        return collector.run(
            {},
            table=table,
            ec2_factory=lambda region: client or FakeEc2(),
            now=start,
            clock=_Stepper(start),
        )

    def test_scope_refusal_after_success_writes_zero_current_calls(self, collector, monkeypatch):
        monkeypatch.setenv("MAX_CALLS_PER_HOUR", "3")
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        assert self._succeed_once(collector, table, start)["status"] == "complete"
        assert table.items[("_supportability-status", "latest")]["calls_made"] == 3

        at = start + timedelta(minutes=30)
        result = collector.run(
            {},
            table=table,
            ec2_factory=lambda region: FakeEc2(),
            now=at,
            clock=_Stepper(at),
        )
        assert result["status"] == "scope_exceeds_budget"
        status = table.items[("_supportability-status", "latest")]
        assert status["calls_made"] == 0
        assert status["calls_last_hour"] == 3
        assert status["max_calls_per_hour"] == 3
        assert status["planned_calls"] == 3

    @pytest.mark.parametrize(
        ("client_factory", "expected"),
        [
            (lambda: FakeEc2(fail_code="Throttling"), "throttled"),
            (lambda: FakeEc2(enabled=False), "not_enabled"),
        ],
    )
    def test_attributes_exits_after_success_refresh_counters(
        self, collector, client_factory, expected
    ):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        assert self._succeed_once(collector, table, start)["status"] == "complete"

        at = start + timedelta(minutes=30)
        result = collector.run({}, table=table, ec2_factory=lambda region: client_factory(), now=at)
        assert result["status"] == expected
        status = table.items[("_supportability-status", "latest")]
        assert status["calls_made"] == 1
        assert status["calls_last_hour"] == 4
        assert status["max_calls_per_hour"] == 40
        assert status["planned_calls"] == 3

    @pytest.mark.parametrize(
        ("code", "expected", "dormant"),
        [
            ("Throttling", "throttled", False),
            ("AccessDenied", "iam_access_denied", True),
        ],
    )
    def test_mid_run_failures_refresh_counters(
        self, collector, monkeypatch, code, expected, dormant
    ):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        assert self._succeed_once(collector, table, start)["status"] == "complete"

        def fail_scores(**request):
            raise ClientError({"Error": {"Code": code, "Message": "no"}}, "Scores")

        at = start + timedelta(minutes=30)
        client = FakeEc2()
        client.get_capacity_manager_supportability_scores = fail_scores
        result = collector.run({}, table=table, ec2_factory=lambda region: client, now=at)
        assert result["status"] == expected
        status = (
            table.items[(" _supportability-status", "latest")]
            if False
            else table.items[("_supportability-status", "latest")]
        )
        assert status["calls_made"] == 2
        assert status["calls_last_hour"] == 5
        assert status["max_calls_per_hour"] == 40
        assert status["planned_calls"] == 3
        assert ("dormant_until" in status) is dormant

    def test_denial_recovery_without_probe_pair_keeps_state_and_dormancy(
        self, collector, monkeypatch
    ):
        monkeypatch.setenv("COLLECTION_REGIONS", "us-east-2,us-east-1")
        now = datetime(2026, 1, 2, tzinfo=UTC)
        dormant = (now - timedelta(hours=1)).isoformat()
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": "iam_access_denied",
                    "reason": "AccessDenied",
                    "dormant_until": dormant,
                }
            ]
        )
        home = FakeEc2(az_ids=[])
        collection = FakeEc2(az_ids=["use1-az1"])

        def factory(region):
            return home if region == "us-east-2" else collection

        result = collector.run({}, table=table, ec2_factory=factory, now=now)
        assert result["status"] == "iam_access_denied"
        status = table.items[("_supportability-status", "latest")]
        assert status["status"] == "iam_access_denied"
        assert status["dormant_until"] == (now + timedelta(hours=24)).isoformat()
        assert status["calls_made"] == 1
        assert status["calls_last_hour"] == 1
        assert status["max_calls_per_hour"] == 40
        assert [kind for kind, _ in home.calls] == ["attributes"]
        assert collection.calls == []

    def test_denial_recovery_with_no_scoring_plan_is_attributes_only(self, collector):
        now = datetime(2026, 1, 2, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": "denied_or_not_entitled",
                    "dormant_until": (now - timedelta(hours=1)).isoformat(),
                }
            ]
        )
        client = FakeEc2(az_ids=[])
        result = collector.run({}, table=table, ec2_factory=lambda region: client, now=now)
        assert result["status"] == "recovered"
        status = table.items[("_supportability-status", "latest")]
        assert status["status"] == "ready"
        assert status["calls_made"] == 1
        assert status["max_calls_per_hour"] == 40
        assert [kind for kind, _ in client.calls] == ["attributes"]

    @pytest.mark.parametrize("state", ["iam_access_denied", "denied_or_not_entitled"])
    def test_denial_recovery_with_no_scoring_calls_can_use_attributes(
        self, collector, monkeypatch, state
    ):
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", "")
        now = datetime(2026, 1, 2, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": state,
                    "dormant_until": (now - timedelta(hours=1)).isoformat(),
                }
            ]
        )
        result = collector.run(
            {},
            table=table,
            ec2_factory=lambda region: FakeEc2(az_ids=[]),
            now=now,
        )
        assert result["status"] == "recovered"
        status = table.items[("_supportability-status", "latest")]
        assert status["status"] == "ready"
        assert status["calls_made"] == 1
        assert status["max_calls_per_hour"] == 40

    def test_lambda_unexpected_failure_reports_calls_before_raising(self, collector, monkeypatch):
        table = FakeDynamoTable()
        client = FakeEc2(malformed=True)

        class Resource:
            def __init__(self, *args, **kwargs):
                pass

            def Table(self, name):
                return table

        monkeypatch.setattr(collector.boto3, "resource", lambda *a, **k: Resource())
        monkeypatch.setattr(collector.boto3, "client", lambda *a, **k: client)
        with pytest.raises(ValueError, match="malformed"):
            collector.lambda_handler({}, None)
        status = table.items[("_supportability-status", "latest")]
        assert status["status"] == "failed"
        assert status["reason"] == "ValueError"
        assert status["calls_made"] == 2
        assert status["calls_last_hour"] == 2
        assert status["max_calls_per_hour"] == 40

    def test_four_amount_cap_40_sixty_thirty_sequence(self, collector, monkeypatch):
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", ",".join(f"type{i}" for i in range(81)))
        monkeypatch.setenv("AMOUNTS", "1,2,4,8")
        monkeypatch.setenv("MAX_CALLS_PER_HOUR", "40")
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        client = FakeEc2(az_ids=[f"use1-az{i}" for i in range(6)])
        statuses = []
        for minutes in (0, 30, 60, 90, 120, 150):
            at = start + timedelta(minutes=minutes)
            result = collector.run(
                {},
                table=table,
                ec2_factory=lambda region: client,
                now=at,
                clock=_Stepper(at),
            )
            statuses.append(result["status"])
        assert statuses == [
            "complete",
            "scope_exceeds_budget",
            "scope_exceeds_budget",
            "complete",
            "scope_exceeds_budget",
            "scope_exceeds_budget",
        ]
        first = table.items[("_supportability-status", "latest")]
        assert first["calls_made"] == 0  # last run was a zero-call refusal
        assert first["max_calls_per_hour"] == 40

    def test_one_four_completes_every_thirty_minutes(self, collector, monkeypatch):
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", ",".join(f"type{i}" for i in range(81)))
        monkeypatch.setenv("AMOUNTS", "1,4")
        monkeypatch.setenv("MAX_CALLS_PER_HOUR", "40")
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        client = FakeEc2(az_ids=[f"use1-az{i}" for i in range(6)])
        outcomes = []
        for minutes in (0, 30):
            at = start + timedelta(minutes=minutes)
            result = collector.run(
                {},
                table=table,
                ec2_factory=lambda region: client,
                now=at,
                clock=_Stepper(at),
            )
            outcomes.append(result["status"])
            status = table.items[("_supportability-status", "latest")]
            assert status["calls_made"] == 13
        assert outcomes == ["complete", "complete"]
        assert status["calls_last_hour"] == 26
        assert status["max_calls_per_hour"] == 40

    @pytest.mark.parametrize(
        ("instance_types", "amounts", "expected_calls"),
        [
            (SUPPORTABILITY_77, [1, 4], 11),
            (WATCH_81, [1, 4], 13),
            (SUPPORTABILITY_77, [1], 6),
            (SUPPORTABILITY_77, [1, 2, 4, 8], 21),
        ],
        ids=["77-two-amounts", "81-two-amounts", "77-one-amount", "77-four-amounts"],
    )
    def test_config_shaped_plan_call_counts(
        self, collector, monkeypatch, instance_types, amounts, expected_calls
    ):
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", ",".join(instance_types))
        monkeypatch.setenv("AMOUNTS", ",".join(str(amount) for amount in amounts))
        table = FakeDynamoTable()
        client = FakeEc2(az_ids=[f"use1-az{i}" for i in range(6)])
        result = _run(collector, table, client)
        assert result["status"] == "complete"
        assert result["planned_calls"] == expected_calls

    def test_default_complete_run_writes_321_items(self, collector, monkeypatch):
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", ",".join(SUPPORTABILITY_77))
        monkeypatch.setenv("AMOUNTS", "1,4")
        table = FakeDynamoTable()
        client = FakeEc2(az_ids=[f"use1-az{i}" for i in range(6)])
        result = _run(collector, table, client)
        assert result["status"] == "complete"
        assert result["planned_calls"] == 11
        # 308 data writes (2 * 77 types * 2 amounts) + 13 metadata writes
        # (11 ledger entries, the lock and the final status/pointer).
        assert len(table.puts) == 321

    def test_77_one_four_completes_every_thirty_minutes(self, collector, monkeypatch):
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", ",".join(SUPPORTABILITY_77))
        monkeypatch.setenv("AMOUNTS", "1,4")
        monkeypatch.setenv("MAX_CALLS_PER_HOUR", "40")
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        client = FakeEc2(az_ids=[f"use1-az{i}" for i in range(6)])
        outcomes = []
        for minutes in (0, 30, 60, 90):
            at = start + timedelta(minutes=minutes)
            result = collector.run(
                {},
                table=table,
                ec2_factory=lambda region: client,
                now=at,
                clock=_Stepper(at),
            )
            outcomes.append(result["status"])
        assert outcomes == ["complete"] * 4
        status = table.items[("_supportability-status", "latest")]
        assert status["calls_made"] == 11
        assert status["calls_last_hour"] == 22

    def test_77_single_amount_completes_every_thirty_minutes(self, collector, monkeypatch):
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", ",".join(SUPPORTABILITY_77))
        monkeypatch.setenv("AMOUNTS", "1")
        monkeypatch.setenv("MAX_CALLS_PER_HOUR", "40")
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        client = FakeEc2(az_ids=[f"use1-az{i}" for i in range(6)])
        outcomes = []
        for minutes in (0, 30):
            at = start + timedelta(minutes=minutes)
            result = collector.run(
                {},
                table=table,
                ec2_factory=lambda region: client,
                now=at,
                clock=_Stepper(at),
            )
            outcomes.append(result["status"])
        assert outcomes == ["complete", "complete"]
        status = table.items[("_supportability-status", "latest")]
        assert status["calls_made"] == 6
        assert status["calls_last_hour"] == 12
        assert status["max_calls_per_hour"] == 40

    @pytest.mark.parametrize(
        ("cap", "expected_statuses"),
        [
            (40, ["complete", "scope_exceeds_budget", "complete"]),
            (50, ["complete", "complete", "complete"]),
        ],
    )
    def test_77_four_amounts_hourly_cap_behavior(
        self, collector, monkeypatch, cap, expected_statuses
    ):
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", ",".join(SUPPORTABILITY_77))
        monkeypatch.setenv("AMOUNTS", "1,2,4,8")
        monkeypatch.setenv("MAX_CALLS_PER_HOUR", str(cap))
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        client = FakeEc2(az_ids=[f"use1-az{i}" for i in range(6)])
        outcomes = []
        for minutes in (0, 60, 120):
            at = start + timedelta(minutes=minutes)
            result = collector.run(
                {},
                table=table,
                ec2_factory=lambda region: client,
                now=at,
                clock=_Stepper(at),
            )
            assert result["planned_calls"] == 21
            outcomes.append(result["status"])
        assert outcomes == expected_statuses
        status = table.items[("_supportability-status", "latest")]
        assert status["calls_made"] == 21
        assert status["max_calls_per_hour"] == cap
        if cap == 50:
            assert status["calls_last_hour"] == 21


class _BrokenEc2(FakeEc2):
    """One Region whose Availability Zone discovery fails."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    def describe_availability_zones(self, **kwargs: Any) -> dict[str, Any]:
        raise self.error


def _auth_failure() -> ClientError:
    return client_error("AuthFailure", message="no", operation="Describe")


def _endpoint_failure() -> EndpointConnectionError:
    return EndpointConnectionError(endpoint_url="https://ec2.us-west-2.amazonaws.com")


class TestRegionDiscoveryFailures:
    @pytest.mark.parametrize(
        ("error", "code"),
        [(_auth_failure(), "AuthFailure"), (_endpoint_failure(), "EndpointConnectionError")],
    )
    def test_healthy_regions_are_observed_and_pointer_is_kept(
        self, collector, monkeypatch, caplog, error, code
    ):
        monkeypatch.setenv("COLLECTION_REGIONS", "us-east-1,us-west-2")
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        first = _run(collector, table, FakeEc2(), start)
        candidates = len(_items(table, "_supportability#"))
        observations = len(_items(table, "_supportability-obs#"))
        healthy, broken = FakeEc2(), _BrokenEc2(error)

        result = collector.run(
            {},
            table=table,
            ec2_factory=lambda region: broken if region == "us-west-2" else healthy,
            now=start + timedelta(hours=2),
        )

        assert result["status"] == "failed"
        assert result["discovery_errors"] == {"us-west-2": code}
        status = table.items[("_supportability-status", "latest")]
        assert status["status"] == "failed"
        assert status["reason"] == "region_discovery_failed"
        assert status["discovery_errors"] == {"us-west-2": code}
        assert status["latest_complete_snapshot_id"] == first["snapshot_id"]
        assert status["last_success_at"] == start.isoformat()
        assert "dormant_until" not in status
        assert len(_items(table, "_supportability#")) == candidates
        assert len(_items(table, "_supportability-obs#")) > observations
        assert "us-west-2" in caplog.text

        recovered = _run(collector, table, FakeEc2(), start + timedelta(hours=4))
        assert recovered["status"] == "complete"
        status = table.items[("_supportability-status", "latest")]
        assert status["discovery_errors"] == {}
        assert status["latest_complete_snapshot_id"] == recovered["snapshot_id"]

    def test_every_region_failing_keeps_pointer_and_makes_no_call(self, collector):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        table = FakeDynamoTable()
        first = _run(collector, table, FakeEc2(), start)
        candidates = len(_items(table, "_supportability#"))
        broken = _BrokenEc2(_endpoint_failure())

        result = _run(collector, table, broken, start + timedelta(hours=2))

        assert result["status"] == "failed"
        assert broken.calls == []
        status = table.items[("_supportability-status", "latest")]
        assert status["status"] == "failed"
        assert status["calls_made"] == 0
        assert status["latest_complete_snapshot_id"] == first["snapshot_id"]
        assert len(_items(table, "_supportability#")) == candidates

    @pytest.mark.parametrize("healthy_azs", [["use1-az1"], []])
    def test_recovery_with_a_failing_collection_region(self, collector, monkeypatch, healthy_azs):
        monkeypatch.setenv("COLLECTION_REGIONS", "us-east-1,us-west-2")
        now = datetime(2026, 1, 2, tzinfo=UTC)
        table = FakeDynamoTable(
            [
                {
                    "pk": "_supportability-status",
                    "sk": "latest",
                    "status": "iam_access_denied",
                    "dormant_until": (now - timedelta(hours=1)).isoformat(),
                }
            ]
        )
        clients = {
            "us-east-2": FakeEc2(az_ids=[]),
            "us-east-1": FakeEc2(az_ids=healthy_azs),
            "us-west-2": _BrokenEc2(_endpoint_failure()),
        }

        result = collector.run({}, table=table, ec2_factory=clients.__getitem__, now=now)

        status = table.items[("_supportability-status", "latest")]
        assert status["calls_made"] == 1
        if healthy_azs:
            assert result["status"] == status["status"] == "iam_access_denied"
            assert "dormant_until" in status
        else:
            assert result["status"] == status["status"] == "failed"
            assert status["discovery_errors"] == {"us-west-2": "EndpointConnectionError"}
            assert "dormant_until" not in status


class TestDormancy:
    @pytest.mark.parametrize(
        ("state", "client_type"),
        [
            ("not_enabled", FakeEc2),
            ("iam_access_denied", FakeEc2),
            ("sdk_too_old", OldEc2),
        ],
    )
    def test_future_dormancy_makes_no_call_and_keeps_status(self, collector, state, client_type):
        now = datetime(2026, 1, 2, tzinfo=UTC)
        item = {
            "pk": "_supportability-status",
            "sk": "latest",
            "status": state,
            "dormant_until": (now + timedelta(hours=1)).isoformat(),
        }
        table = FakeDynamoTable([item])
        client = client_type()

        result = _run(collector, table, client, now)

        assert result["status"] == state
        assert client.calls == []
        assert table.items[("_supportability-status", "latest")] == item

    def test_rebuilt_sdk_recovers_before_dormancy_ends(self, collector):
        now = datetime(2026, 1, 2, tzinfo=UTC)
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
        client = FakeEc2()

        result = _run(collector, table, client, now)

        assert result["status"] == "sdk_recovered"
        assert client.calls == []
        assert table.items[("_supportability-status", "latest")]["status"] == "ready"
