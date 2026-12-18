"""Tests for the display-only supportability plan and read model."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from cli.capacity.supportability import (
    ADVISORY_NOTE,
    OPERATIONAL_STATES,
    REMEDIATION,
    CapacitySupportabilityStore,
    build_supportability_plan,
    canonical_request,
    config_id_for,
    disabled_document,
    observation_pk,
    observation_sk,
    score_state,
    snapshot_pk,
    snapshot_sk,
    unavailable_document,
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


def _history_lower_bound(query: dict[str, Any]) -> str:
    """The sort-key lower bound of a history Query's key condition."""
    sort_key_condition = query["KeyConditionExpression"].get_expression()["values"][1]
    return str(sort_key_condition.get_expression()["values"][1])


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
        # status, then the exact-amount lookup (miss), then the pair's amounts.
        table = FakeTable([[_status()], [], [_snapshot()]])
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        document = store.current_document(
            "g5.xlarge",
            "us-east-1",
            4,
            now=datetime(2026, 1, 1, 1, tzinfo=UTC),
        )
        assert document["state"] == "amount_not_collected"
        assert document["configured_amounts"] == [1]
        assert document["scores"] == {}
        assert "nearest-amount" in document["remediation"]
        assert "amount" not in document["coverage"]

    def test_uncollected_pair_is_not_collected_not_an_amount_miss(self):
        table = FakeTable([[_status()], [], []])
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        document = store.current_document("g5.xlarge", "eu-west-1", 1)
        assert document["state"] == "not_collected"
        assert "configured_amounts" not in document
        assert "remediation" not in document

    def test_no_pointer_without_collector_status_is_not_collected(self):
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = FakeTable([[]])
        document = store.current_document("g5.xlarge", "us-east-1", 1)
        assert document["state"] == "not_collected"
        assert document["collector"]["status"] == "not_collected"

    @pytest.mark.parametrize("state", sorted(OPERATIONAL_STATES))
    def test_operational_states_stay_distinct_without_a_pointer(self, state):
        status = {
            "status": state,
            "reason": "SomeCode",
            "planned_calls": 9,
            "calls_last_hour": 38,
            "max_calls_per_hour": 40,
        }
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = FakeTable([[status]])
        document = store.current_document("g5.xlarge", "us-east-1", 1)
        assert document["state"] == state
        assert document["enabled"] is True
        assert document["remediation"] == REMEDIATION[state]
        collector = document["collector"]
        assert collector["status"] == state
        assert collector["reason"] == "SomeCode"
        assert (collector["planned_calls"], collector["max_calls_per_hour"]) == (9, 40)
        assert collector["calls_last_hour"] == 38

    def test_operational_state_outranks_a_prior_snapshot_but_keeps_it(self):
        table = FakeTable([[_status(status="throttled", reason="Throttling")], [_snapshot()]])
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        document = store.current_document(
            "g5.xlarge", "us-east-1", 1, now=datetime(2026, 1, 1, 1, tzinfo=UTC)
        )
        assert document["state"] == "throttled"
        assert document["stale"] is False
        assert document["scores"]["use1-az1"]["score"] == "high"
        assert document["coverage"]["best_observed_az"] == "use1-az1"

    def test_operational_state_with_pointer_and_no_candidate_stays_operational(self):
        table = FakeTable([[_status(status="denied_or_not_entitled")], []])
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        document = store.current_document("g5.xlarge", "us-east-1", 4)
        assert document["state"] == "denied_or_not_entitled"
        assert len(table.queries) == 2  # no amount probing while the collector is refused

    def test_disabled_flag_answers_without_reading_the_table(self):
        table = FakeTable([])
        store = CapacitySupportabilityStore(table_name="t", region="us-east-1")
        store._table = table
        document = store.current_document("g5.xlarge", "us-east-1", 1, enabled=False)
        assert document["enabled"] is False
        assert document["state"] == "disabled"
        assert table.queries == []

    def test_disabled_and_unavailable_documents_have_the_stable_keys(self):
        full = {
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
        disabled = disabled_document("g5.xlarge", "us-east-1", 4, message="hint")
        unavailable = unavailable_document("g5.xlarge", "us-east-1", 4)
        assert full <= set(disabled)
        assert full <= set(unavailable)
        assert disabled["enabled"] is False and disabled["message"] == "hint"
        # A transient read failure does not claim the feature is disabled.
        assert unavailable["enabled"] is True
        assert unavailable["state"] == "read_unavailable"
        assert "message" in unavailable

    def test_history_uses_the_injected_now(self):
        table = FakeTable([[]])
        store = CapacitySupportabilityStore(
            table_name="t", region="us-east-1", now=datetime(2026, 1, 2, tzinfo=UTC)
        )
        store._table = table
        store.history_summary("g5.xlarge", "us-east-1", hours_back=24)
        assert _history_lower_bound(table.queries[0]) == "at#2026-01-01T00:00:00+00:00"
        store.history_summary(
            "g5.xlarge", "us-east-1", hours_back=24, now=datetime(2026, 1, 5, tzinfo=UTC)
        )
        assert _history_lower_bound(table.queries[1]) == "at#2026-01-04T00:00:00+00:00"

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
