"""Tests for the display-only supportability plan and read model."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from cli.capacity.supportability import (
    ADVISORY_NOTE,
    CapacitySupportabilityStore,
    build_supportability_plan,
    canonical_request,
    config_id_for,
    observation_pk,
    observation_sk,
    score_state,
    snapshot_pk,
    snapshot_sk,
)


class TestPlan:
    def test_stable_sorted_canonical_packing(self):
        plan = build_supportability_plan(
            instance_types=["p5.48xlarge", "g5.xlarge", "g5.xlarge"],
            az_ids_by_region={"us-east-1": ["use1-az2", "use1-az1"]},
            amounts=[4, 1],
        )
        assert [item.amount for item in plan.requests] == [1, 4]
        assert [item.request["InstanceTypes"] for item in plan.requests] == [
            ["g5.xlarge", "p5.48xlarge"],
            ["g5.xlarge", "p5.48xlarge"],
        ]
        assert plan.requests[0].request["CapacityAvailabilityZoneIds"] == [
            "use1-az1",
            "use1-az2",
        ]
        assert plan.planned_calls == 3
        assert plan.plan_digest
        assert plan.requests[0].config_id == config_id_for(plan.requests[0].request)

    def test_service_limits_and_pair_uniqueness(self):
        types = [f"type{index}" for index in range(120)]
        azs = [f"az-{index}" for index in range(10)]
        plan = build_supportability_plan(
            instance_types=types,
            az_ids_by_region={"us-east-1": azs},
            amounts=[1],
        )
        pairs = []
        for item in plan.requests:
            request = item.request
            assert len(request["CapacityAvailabilityZoneIds"]) <= 10
            assert len(request["InstanceTypes"]) <= 50
            assert (
                len(request["CapacityAvailabilityZoneIds"]) * len(request["InstanceTypes"]) <= 100
            )
            pairs.extend(
                (az, instance_type)
                for az in request["CapacityAvailabilityZoneIds"]
                for instance_type in request["InstanceTypes"]
            )
        assert len(pairs) == len(set(pairs)) == 1200
        assert plan.planned_calls == len(plan.requests) + 1

    def test_more_than_ten_azs_fails_instead_of_colliding(self):
        with pytest.raises(ValueError, match="at most 10"):
            build_supportability_plan(
                instance_types=["g5.xlarge"],
                az_ids_by_region={"us-east-1": [f"az-{i}" for i in range(11)]},
                amounts=[1],
            )

    def test_empty_scope_has_only_the_attributes_call(self):
        plan = build_supportability_plan(
            instance_types=[], az_ids_by_region={"us-east-1": []}, amounts=[1, 4]
        )
        assert plan.requests == ()
        assert plan.planned_calls == 1

    def test_key_helpers_and_score_states(self):
        assert snapshot_pk("on-demand", "g5.xlarge", "us-east-1") == (
            "_supportability#on-demand#g5.xlarge#us-east-1"
        )
        assert observation_pk("on-demand", "g5.xlarge", "us-east-1") == (
            "_supportability-obs#on-demand#g5.xlarge#us-east-1"
        )
        assert snapshot_sk("abc", 4) == "snap#abc#000004"
        assert observation_sk("2026-01-01T00:00:00+00:00", 1) == (
            "at#2026-01-01T00:00:00+00:00#000001"
        )
        assert score_state("low") == {"state": "observed", "score": "low"}
        assert score_state("future") == {
            "state": "unknown_service_value",
            "raw_service_value": "future",
        }
        assert canonical_request({"b": 1, "a": 2}) == '{"a":2,"b":1}'


class FakeTable:
    """Query-only fake; it deliberately has no get_item method."""

    def __init__(self, responses: list[list[dict[str, Any]]]):
        self.responses = list(responses)
        self.queries: list[dict[str, Any]] = []
        self.items: list[dict[str, Any]] = []

    def query(self, **kwargs: Any) -> dict[str, Any]:
        self.queries.append(kwargs)
        items = self.responses.pop(0) if self.responses else []
        return {"Items": items}

    def put_item(self, *, Item: dict[str, Any], **kwargs: Any) -> None:
        self.items.append(Item)


def _status(**overrides: Any) -> dict[str, Any]:
    item = {
        "pk": "_supportability-status",
        "sk": "latest",
        "status": "complete",
        "latest_complete_snapshot_id": "snap1",
        "latest_complete_at": "2026-01-01T00:00:00+00:00",
        "home_region": "us-east-2",
        "organizations_access": False,
        "botocore_version": "1.44.15",
    }
    item.update(overrides)
    return item


def _snapshot(**overrides: Any) -> dict[str, Any]:
    item = {
        "pk": "_supportability#on-demand#g5.xlarge#us-east-1",
        "sk": "snap#snap1#000001",
        "snapshot_id": "snap1",
        "scored_instance_type": "g5.xlarge",
        "region": "us-east-1",
        "amount": 1,
        "observed_at": "2026-01-01T00:00:00+00:00",
        "valid_until": "2026-01-01T02:00:00+00:00",
        "scores": {
            "use1-az1": {"state": "observed", "score": "high"},
            "use1-az2": {"state": "observed", "score": "low"},
            "use1-az3": {"state": "observed", "score": "unsupported"},
            "use1-az4": {"state": "unknown_service_value", "raw_service_value": "future"},
            "use1-az5": {"state": "missing_from_response"},
        },
    }
    item.update(overrides)
    return item


class TestStore:
    def test_current_document_is_exact_and_query_only(self):
        table = FakeTable([[_status()], [_snapshot()]])
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        document = store.current_document(
            "g5.xlarge",
            "us-east-1",
            1,
            now=datetime(2026, 1, 1, 1, tzinfo=UTC),
        )
        assert document["enabled"] is True
        assert document["snapshot_id"] == "snap1"
        assert document["state"] == "observed"
        assert document["scores"]["use1-az1"] == {"state": "observed", "score": "high"}
        assert document["coverage"]["best_observed_az"] == "use1-az1"
        assert document["coverage"]["best_observed_score"] == "high"
        assert document["coverage"]["observed_az_ids"] == [
            "use1-az1",
            "use1-az2",
            "use1-az3",
            "use1-az4",
        ]
        assert document["coverage"]["counts_by_state"] == {
            "high": 1,
            "low": 1,
            "missing_from_response": 1,
            "unknown_service_value": 1,
            "unsupported": 1,
        }
        assert document["note"] == ADVISORY_NOTE
        assert len(table.queries) == 2
        assert all("IndexName" not in query for query in table.queries)

    def test_stale_snapshot_remains_readable_with_age(self):
        table = FakeTable([[_status()], [_snapshot()]])
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        document = store.current_document(
            "g5.xlarge",
            "us-east-1",
            1,
            now=datetime(2026, 1, 1, 3, tzinfo=UTC),
        )
        assert document["stale"] is True
        assert document["state"] == "stale"
        assert document["coverage"]["fresh_az_ids"] == []
        assert document["scores"]["use1-az1"]["score"] == "high"

    def test_exact_amount_miss_has_no_nearest_amount(self):
        table = FakeTable([[_status()], []])
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        document = store.current_document(
            "g5.xlarge",
            "us-east-1",
            4,
            now=datetime(2026, 1, 1, 1, tzinfo=UTC),
        )
        assert document["state"] == "amount_not_collected"
        assert document["scores"] == {}
        assert "nearest-amount" in document["remediation"]
        assert "amount" not in document["coverage"]

    def test_no_pointer_is_not_collected(self):
        table = FakeTable([[{"status": "scope_exceeds_budget"}]])
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        document = store.current_document("g5.xlarge", "us-east-1", 1)
        assert document["state"] == "not_collected"
        assert document["collector"]["status"] == "scope_exceeds_budget"

    def test_history_counts_and_transitions(self):
        observations = [
            {
                "observed_at": "2026-01-01T00:00:00+00:00",
                "amount": 1,
                "scores": {"use1-az1": {"state": "observed", "score": "low"}},
            },
            {
                "observed_at": "2026-01-01T01:00:00+00:00",
                "amount": 1,
                "scores": {"use1-az1": {"state": "observed", "score": "medium"}},
            },
        ]
        table = FakeTable([observations])
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        summary = store.history_summary("g5.xlarge", "us-east-1", hours_back=24)
        assert summary["observation_count"] == 2
        assert summary["counts_by_state"] == {"low": 1, "medium": 1}
        assert summary["transitions"] == [
            {
                "az_id": "use1-az1",
                "amount": 1,
                "from": "low",
                "to": "medium",
                "observed_at": "2026-01-01T01:00:00+00:00",
            }
        ]

    def test_pagination_and_snapshot_amount_queries(self):
        class PagedTable(FakeTable):
            def __init__(self):
                super().__init__([])
                self.calls = 0

            def query(self, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {"Items": [{"pk": "a"}], "LastEvaluatedKey": {"pk": "a"}}
                return {"Items": [{"pk": "b"}]}

        table = PagedTable()
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        assert store._query() == [{"pk": "a"}, {"pk": "b"}]
        assert table.calls == 2

        no_pointer = FakeTable([[]])
        store._table = no_pointer
        assert store.get_snapshot("g5.xlarge", "us-east-1", 1) is None
        assert store.get_snapshot_amounts("g5.xlarge", "us-east-1") == []

        with_pointer = FakeTable([[_snapshot()], [_snapshot()]])
        store._table = with_pointer
        assert (
            store.get_snapshot("g5.xlarge", "us-east-1", 1, snapshot_id="snap1")["snapshot_id"]
            == "snap1"
        )
        amounts = store.get_snapshot_amounts("g5.xlarge", "us-east-1", snapshot_id="snap1")
        assert len(amounts) == 1

    def test_invalid_and_naive_timestamps(self):
        from cli.capacity.supportability import _parse_iso

        assert _parse_iso("not-a-date") is None
        naive = _parse_iso("2026-01-01T00:00:00")
        assert naive is not None
        assert naive.tzinfo is not None

    def test_store_resolution_fallbacks(self, monkeypatch):
        from cli.capacity import supportability

        monkeypatch.setenv("CAPACITY_HISTORY_TABLE_NAME", "env-table")
        monkeypatch.setenv("DYNAMODB_REGION", "us-west-2")
        monkeypatch.setattr(
            "cli.config.get_config", lambda: (_ for _ in ()).throw(RuntimeError("no config"))
        )
        store = supportability.get_capacity_supportability_store()
        assert store.table_name == "env-table"
        assert store._region == "us-west-2"

        monkeypatch.delenv("CAPACITY_HISTORY_TABLE_NAME")
        monkeypatch.delenv("DYNAMODB_REGION")
        monkeypatch.delenv("REGION", raising=False)
        assert supportability._resolve_table_name() == "gco-capacity-history"
        assert supportability._resolve_region() == "us-east-1"

        monkeypatch.setattr(
            "cli.config.get_config",
            lambda: type(
                "Config",
                (),
                {"project_name": "proj", "global_region": "eu-west-1"},
            )(),
        )
        assert supportability._resolve_table_name() == "proj-capacity-history"
        assert supportability._resolve_region() == "eu-west-1"

        monkeypatch.setattr(
            "cli.config.get_config",
            lambda: type("Config", (), {"project_name": "", "global_region": ""})(),
        )
        assert supportability._resolve_table_name() == "gco-capacity-history"
        assert supportability._resolve_region() == "us-east-1"
