"""Finished central queue records expire, and the queue workers give the ones
that finished before expiry existed an expiry too. Every write in
`gco/services/template_store.py` that finishes a record (a terminal
`transition_job`, `cancel_job`, `record_job_failure`, the legacy migration's
fenced failure) sets the DynamoDB TTL attribute `ttl` to the finish time plus
the retention (`CENTRAL_QUEUE_RECORD_RETENTION_DAYS`, default 90, clamped to
1-3650), and no other write sets one. `backfill_record_expiry_for_region`
reads a bounded slice of the Region's finished records without a `ttl`
through the target-region/status index (one cursor per status, fair shares, a
rotating start), writes each the later of its finish time plus the retention
and now plus 7 days, conditional on it still having none, tolerates lost
races and records DynamoDB refuses, and starts the next sweep a day after one
completes. MagicMock tables pin the requests; moto runs them against
DynamoDB's own expression rules.

The jobs table had ``time_to_live_attribute="ttl"`` from the start, but no
writer ever set ``ttl``, so every record, with its manifest, stayed in the
table and its four all-attribute indexes forever. The records also back the
queue API's idempotency keys, so the docs say how long a key holds.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import aws_cdk as cdk
import boto3
import pytest
from moto import mock_aws

import gco.services.template_store as template_store
from gco.config import config_loader
from gco.config.config_loader import ConfigLoader
from gco.services.template_store import JobStatus, JobStore
from tests._aws import client_error
from tests._floci import create_jobs_table

ROOT = Path(__file__).resolve().parent.parent
DAY = 86_400
REGION = "us-east-1"
#: A fixed "now" for the backfill: 2027-01-15T08:00:00Z.
NOW = 1_800_000_000


def _iso(epoch: int) -> str:
    return (
        datetime.fromtimestamp(epoch, UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


def _epoch(timestamp: str) -> int:
    return int(datetime.fromisoformat(timestamp).timestamp())


def _page(
    items: list[Any],
    *,
    scanned: int | None = None,
    last_key: Any = None,
) -> dict[str, Any]:
    response: dict[str, Any] = {
        "Items": items,
        "ScannedCount": len(items) if scanned is None else scanned,
    }
    if last_key is not None:
        response["LastEvaluatedKey"] = last_key
    return response


def _finished(job_id: str, status: str = "succeeded", **fields: Any) -> dict[str, Any]:
    return {"job_id": job_id, "status": status, "target_region": REGION, **fields}


@pytest.fixture
def table() -> MagicMock:
    return MagicMock()


@pytest.fixture
def store(table: MagicMock, monkeypatch: pytest.MonkeyPatch) -> JobStore:
    monkeypatch.delenv("CENTRAL_QUEUE_RECORD_RETENTION_DAYS", raising=False)
    with patch("gco.services.template_store.boto3.resource") as resource:
        resource.return_value.Table.return_value = table
        return JobStore(table_name="gco-jobs", region="us-east-2")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The store's clock: wall time fixed at :data:`NOW`, a monotonic time tests move."""
    fake = SimpleNamespace(wall=NOW, monotonic_now=1_000.0)
    monkeypatch.setattr(
        template_store,
        "time",
        SimpleNamespace(time=lambda: fake.wall, monotonic=lambda: fake.monotonic_now),
    )
    return fake


class TestRetentionSetting:
    """How many days a finished record stays, and where that number comes from."""

    @staticmethod
    def _store(**kwargs: Any) -> JobStore:
        with patch("gco.services.template_store.boto3.resource"):
            return JobStore(table_name="gco-jobs", region="us-east-2", **kwargs)

    def test_defaults_to_ninety_days(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CENTRAL_QUEUE_RECORD_RETENTION_DAYS", raising=False)
        assert self._store().record_retention_days == 90

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("30", 30),
            ("3650", 3650),
            ("not-a-number", 90),
            ("0", 1),
            ("-5", 1),
            ("99999", 3650),
        ],
    )
    def test_reads_and_bounds_the_environment(
        self, monkeypatch: pytest.MonkeyPatch, raw: str, expected: int
    ) -> None:
        """Like the claim lease: unreadable reads as the default, out of range is clamped."""
        monkeypatch.setenv("CENTRAL_QUEUE_RECORD_RETENTION_DAYS", raw)
        assert self._store().record_retention_days == expected

    def test_an_explicit_value_wins_over_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CENTRAL_QUEUE_RECORD_RETENTION_DAYS", "30")
        assert self._store(record_retention_days=7).record_retention_days == 7

    def test_the_store_the_config_loader_and_cdk_json_agree(self) -> None:
        shipped = json.loads((ROOT / "cdk.json").read_text(encoding="utf-8"))["context"]
        assert (
            config_loader.DEFAULT_RECORD_RETENTION_DAYS
            == template_store._DEFAULT_RECORD_RETENTION_DAYS
            == shipped["manifest_processor"]["central_queue_record_retention_days"]
            == 90
        )
        assert config_loader.RECORD_RETENTION_DAYS_RANGE == (
            template_store._MIN_RECORD_RETENTION_DAYS,
            template_store._MAX_RECORD_RETENTION_DAYS,
        )

    def test_the_config_loader_defaults_an_old_cdk_json_and_accepts_the_bounds(
        self, valid_cdk_context: dict[str, Any]
    ) -> None:
        """A cdk.json from before the key gets 90; 1 and 3650 are accepted as written."""
        loader = ConfigLoader(cdk.App(context=valid_cdk_context))
        assert loader.get_manifest_processor_config()["central_queue_record_retention_days"] == 90
        for days in (1, 3650):
            context = {
                **valid_cdk_context,
                "manifest_processor": {
                    **valid_cdk_context["manifest_processor"],
                    "central_queue_record_retention_days": days,
                },
            }
            config = ConfigLoader(cdk.App(context=context)).get_manifest_processor_config()
            assert config["central_queue_record_retention_days"] == days


class TestFinishingWritesSetTheExpiry:
    """The write that makes a record terminal carries its ``ttl``; no other write does."""

    def test_a_failure_record_is_written_with_its_expiry(
        self, store: JobStore, table: MagicMock
    ) -> None:
        assert store.record_job_failure(
            "sqs-1", target_region=REGION, namespace="gco-jobs", error="boom"
        )
        item = table.put_item.call_args.kwargs["Item"]
        assert item["status"] == "failed"
        assert item["ttl"] == _epoch(item["completed_at"]) + 90 * DAY

    def test_the_configured_retention_sets_the_expiry(self, table: MagicMock) -> None:
        with patch("gco.services.template_store.boto3.resource") as resource:
            resource.return_value.Table.return_value = table
            store = JobStore(table_name="gco-jobs", region="us-east-2", record_retention_days=7)
        store.record_job_failure("sqs-2", target_region=REGION, namespace="gco-jobs", error="e")
        item = table.put_item.call_args.kwargs["Item"]
        assert item["ttl"] == _epoch(item["completed_at"]) + 7 * DAY

    @pytest.mark.parametrize(
        ("current", "destination"),
        [
            ("running", "succeeded"),
            ("running", "failed"),
            ("pending", "succeeded"),
            ("pending", "failed"),
            ("queued", "cancelled"),
        ],
    )
    def test_a_terminal_transition_sets_the_expiry(
        self, store: JobStore, table: MagicMock, current: str, destination: str
    ) -> None:
        table.get_item.return_value = {
            "Item": _finished(
                "job-1",
                current,
                updated_at="2026-01-01T00:00:00.000000Z",
                status_history="[]",
            )
        }
        table.update_item.return_value = {"Attributes": _finished("job-1", destination)}

        assert (
            store.transition_job(
                "job-1", target_region=REGION, expected_status=current, status=destination
            )
            is not None
        )

        update = table.update_item.call_args.kwargs
        assert "#ttl = :ttl" in update["UpdateExpression"].split(" REMOVE ")[0]
        assert update["ExpressionAttributeNames"] == {"#status": "status", "#ttl": "ttl"}
        values = update["ExpressionAttributeValues"]
        assert values[":ttl"] == _epoch(values[":now"]) + 90 * DAY

    @pytest.mark.parametrize(
        ("current", "destination"), [("queued", "claimed"), ("pending", "running")]
    )
    def test_a_transition_that_does_not_finish_sets_none(
        self, store: JobStore, table: MagicMock, current: str, destination: str
    ) -> None:
        table.get_item.return_value = {
            "Item": _finished("job-1", current, updated_at="2026-01-01T00:00:00.000000Z")
        }
        table.update_item.return_value = {"Attributes": _finished("job-1", destination)}

        store.transition_job(
            "job-1", target_region=REGION, expected_status=current, status=destination
        )

        update = table.update_item.call_args.kwargs
        assert "#ttl" not in update["UpdateExpression"]
        assert update["ExpressionAttributeNames"] == {"#status": "status"}
        assert ":ttl" not in update["ExpressionAttributeValues"]

    def test_a_cancelled_record_gets_its_expiry(self, store: JobStore, table: MagicMock) -> None:
        table.get_item.return_value = {
            "Item": _finished("job-1", "queued", updated_at="2026-01-01T00:00:00.000000Z")
        }

        assert store.cancel_job("job-1", reason="not needed") is True

        update = table.update_item.call_args.kwargs
        assert "#ttl = :ttl" in update["UpdateExpression"]
        assert update["ExpressionAttributeNames"] == {"#status": "status", "#ttl": "ttl"}
        values = update["ExpressionAttributeValues"]
        assert values[":ttl"] == _epoch(values[":now"]) + 90 * DAY

    def test_the_migrations_fenced_failure_gets_its_expiry(
        self, store: JobStore, table: MagicMock
    ) -> None:
        legacy = _finished("claimed-legacy", "claimed", status_history="[]")

        assert store._migrate_legacy_record(legacy, REGION, "claimed") == "failed"

        update = table.update_item.call_args.kwargs
        assert "#ttl = :ttl" in update["UpdateExpression"]
        assert update["ExpressionAttributeNames"]["#ttl"] == "ttl"
        values = update["ExpressionAttributeValues"]
        assert values[":ttl"] == _epoch(values[":now"]) + 90 * DAY

    def test_a_repaired_record_stays_without_one(self, store: JobStore, table: MagicMock) -> None:
        legacy = _finished("queued-legacy", "queued", submitted_at="2024-01-01T00:00:00Z")

        assert store._migrate_legacy_record(legacy, REGION, "queued") == "migrated"

        update = table.update_item.call_args.kwargs
        assert "#ttl" not in update["ExpressionAttributeNames"]
        assert ":ttl" not in update["ExpressionAttributeValues"]

    def test_a_submitted_record_has_no_expiry(self, store: JobStore, table: MagicMock) -> None:
        store.submit_job(
            job_id="job-1",
            manifest={"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "j"}},
            target_region=REGION,
            idempotency_key="key-1",
        )
        assert "ttl" not in table.put_item.call_args.kwargs["Item"]


class TestFinishTime:
    """Which timestamp of a finished record counts as its finish time."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("2027-01-15T08:00:00.000000Z", NOW),
            ("2027-01-15T08:00:00+00:00", NOW),
            ("2027-01-15T10:00:00+02:00", NOW),
            ("2027-01-15T08:00:00", NOW),
            ("not a time", None),
            ("", None),
            (1_800_000_000, None),
            (None, None),
        ],
    )
    def test_reads_iso_timestamps_as_epoch_seconds(
        self, value: object, expected: int | None
    ) -> None:
        """Both the store's ``Z`` and isoformat's ``+00:00``; no offset means UTC."""
        assert template_store._epoch_seconds(value) == expected

    def test_prefers_completed_at_then_cancelled_updated_and_submitted(self) -> None:
        fields = ("completed_at", "cancelled_at", "updated_at", "submitted_at")
        item = {field: _iso(NOW - index * DAY) for index, field in enumerate(fields)}
        for index in range(len(fields)):
            assert template_store._finished_epoch(item) == NOW - index * DAY
            item[fields[index]] = "unreadable"
        assert template_store._finished_epoch(item) is None


class TestBackfill:
    """``backfill_record_expiry_for_region`` against a MagicMock table."""

    def test_reads_finished_records_without_an_expiry_through_the_region_index(
        self, store: JobStore, table: MagicMock, clock: SimpleNamespace
    ) -> None:
        table.query.return_value = _page([])

        stats = store.backfill_record_expiry_for_region(REGION)

        assert stats == {"evaluated": 0, "backfilled": 0, "complete": True}
        queries = [call.kwargs for call in table.query.call_args_list]
        assert [query["ExpressionAttributeValues"][":status"] for query in queries] == [
            "succeeded",
            "failed",
            "cancelled",
        ]
        # 100 records a call, a fair share for each status still to sweep.
        assert [query["Limit"] for query in queries] == [34, 50, 100]
        for query in queries:
            assert query["IndexName"] == "region-status-index"
            assert query["KeyConditionExpression"] == (
                "target_region = :target_region AND #status = :status"
            )
            assert query["FilterExpression"] == "attribute_not_exists(#ttl)"
            assert query["ExpressionAttributeNames"] == {"#status": "status", "#ttl": "ttl"}
            assert query["ExpressionAttributeValues"][":target_region"] == REGION
            assert "ExclusiveStartKey" not in query
        table.update_item.assert_not_called()

    def test_writes_finish_plus_retention_but_never_less_than_seven_days_from_now(
        self, store: JobStore, table: MagicMock, clock: SimpleNamespace
    ) -> None:
        items = [
            _finished("recent", completed_at=_iso(NOW - 10 * DAY)),
            _finished("old", completed_at=_iso(NOW - 200 * DAY)),
            _finished("nearly-due", completed_at=_iso(NOW - 85 * DAY)),
            _finished("cancelled-only", cancelled_at=_iso(NOW - 20 * DAY)),
            _finished("updated-only", updated_at=_iso(NOW - 30 * DAY)),
            _finished("submitted-only", submitted_at="2027-01-15T08:00:00+00:00"),
            _finished("unreadable", completed_at="yesterday", updated_at=12345),
        ]
        table.query.side_effect = [_page(items), _page([]), _page([])]

        stats = store.backfill_record_expiry_for_region(REGION)

        assert stats == {"evaluated": 7, "backfilled": 7, "complete": True}
        written = {
            call.kwargs["Key"]["job_id"]: call.kwargs["ExpressionAttributeValues"][":ttl"]
            for call in table.update_item.call_args_list
        }
        assert written == {
            "recent": NOW + 80 * DAY,
            "old": NOW + 7 * DAY,
            "nearly-due": NOW + 7 * DAY,
            "cancelled-only": NOW + 70 * DAY,
            "updated-only": NOW + 60 * DAY,
            "submitted-only": NOW + 90 * DAY,
            "unreadable": NOW + 90 * DAY,
        }
        for call in table.update_item.call_args_list:
            assert call.kwargs["UpdateExpression"] == "SET #ttl = :ttl"
            assert call.kwargs["ConditionExpression"] == (
                "attribute_exists(job_id) AND attribute_not_exists(#ttl) AND #status = :status"
            )
            assert call.kwargs["ExpressionAttributeNames"] == {"#ttl": "ttl", "#status": "status"}
            assert call.kwargs["ExpressionAttributeValues"][":status"] == "succeeded"

    def test_the_floor_also_holds_a_one_day_retention(
        self, store: JobStore, table: MagicMock, clock: SimpleNamespace
    ) -> None:
        store.record_retention_days = 1
        table.query.side_effect = [
            _page([_finished("today", completed_at=_iso(NOW))]),
            _page([]),
            _page([]),
        ]

        store.backfill_record_expiry_for_region(REGION)

        assert table.update_item.call_args.kwargs["ExpressionAttributeValues"][":ttl"] == (
            NOW + 7 * DAY
        )

    def test_a_lost_race_and_a_refused_record_do_not_stop_the_sweep(
        self,
        store: JobStore,
        table: MagicMock,
        clock: SimpleNamespace,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Another replica's write wins; a record DynamoDB refuses keeps no expiry."""
        items = [_finished(job_id, completed_at=_iso(NOW)) for job_id in ("raced", "huge", "ok")]
        table.query.side_effect = [_page(items), _page([]), _page([])]
        table.update_item.side_effect = [
            client_error("ConditionalCheckFailedException"),
            client_error("ValidationException", message="Item size has exceeded the maximum"),
            {},
        ]

        with caplog.at_level(logging.ERROR, logger="gco.services.template_store"):
            stats = store.backfill_record_expiry_for_region(REGION)

        assert stats == {"evaluated": 3, "backfilled": 1, "complete": True}
        assert table.update_item.call_count == 3
        assert "Cannot set the expiry of finished queue record huge" in caplog.text
        assert "raced" not in caplog.text

    def test_another_write_error_propagates_and_the_page_is_read_again(
        self, store: JobStore, table: MagicMock, clock: SimpleNamespace
    ) -> None:
        page = _page(
            [_finished("a", completed_at=_iso(NOW)), _finished("b", completed_at=_iso(NOW))],
            last_key={"job_id": "b"},
        )
        # The failing call reads the first page; the next reads it again,
        # continues after it, then sweeps the two other statuses.
        table.query.side_effect = [page, page, _page([]), _page([]), _page([])]
        table.update_item.side_effect = [client_error("InternalServerError"), {}, {}]

        with pytest.raises(template_store.ClientError):
            store.backfill_record_expiry_for_region(REGION)
        assert store._record_expiry_cursors == {}

        store.backfill_record_expiry_for_region(REGION)
        second_call_query = table.query.call_args_list[1].kwargs
        assert "ExclusiveStartKey" not in second_call_query
        assert [call.kwargs["Key"]["job_id"] for call in table.update_item.call_args_list] == [
            "a",
            "a",
            "b",
        ]

    def test_small_budgets_rotate_statuses_and_resume_each_from_its_cursor(
        self, store: JobStore, table: MagicMock, clock: SimpleNamespace
    ) -> None:
        cursor = {"job_id": "cursor", "target_region": REGION, "status": "x"}
        table.query.return_value = _page([], scanned=1, last_key=cursor)

        results = [
            store.backfill_record_expiry_for_region(REGION, evaluation_limit=1) for _ in range(4)
        ]

        assert all(
            result == {"evaluated": 1, "backfilled": 0, "complete": False} for result in results
        )
        queries = [call.kwargs for call in table.query.call_args_list]
        assert [query["ExpressionAttributeValues"][":status"] for query in queries] == [
            "succeeded",
            "failed",
            "cancelled",
            "succeeded",
        ]
        assert [query["Limit"] for query in queries] == [1, 1, 1, 1]
        assert all("ExclusiveStartKey" not in query for query in queries[:3])
        assert queries[3]["ExclusiveStartKey"] == cursor
        table.update_item.assert_not_called()

    def test_one_call_never_reads_more_than_its_budget(
        self, store: JobStore, table: MagicMock, clock: SimpleNamespace
    ) -> None:
        def page_of(**kwargs: Any) -> dict[str, Any]:
            count = kwargs["Limit"]
            items = [
                _finished(f"{kwargs['ExpressionAttributeValues'][':status']}-{n}")
                for n in range(count)
            ]
            return _page(items, last_key={"job_id": items[-1]["job_id"]})

        table.query.side_effect = page_of

        stats = store.backfill_record_expiry_for_region(REGION, evaluation_limit=10)

        assert stats == {"evaluated": 10, "backfilled": 10, "complete": False}
        assert table.update_item.call_count == 10
        assert sum(call.kwargs["Limit"] for call in table.query.call_args_list) == 10

    @pytest.mark.parametrize(("requested", "first_limit"), [(0, 1), (10**9, 100)])
    def test_the_budget_is_bounded(
        self,
        store: JobStore,
        table: MagicMock,
        clock: SimpleNamespace,
        requested: int,
        first_limit: int,
    ) -> None:
        table.query.return_value = _page([])
        store.backfill_record_expiry_for_region(REGION, evaluation_limit=requested)
        assert table.query.call_args_list[0].kwargs["Limit"] == first_limit

    def test_a_completed_sweep_waits_a_day_before_the_next(
        self, store: JobStore, table: MagicMock, clock: SimpleNamespace
    ) -> None:
        table.query.return_value = _page([])
        assert store.backfill_record_expiry_for_region(REGION)["complete"] is True
        assert table.query.call_count == 3

        clock.monotonic_now += 24 * 60 * 60 - 1
        assert store.backfill_record_expiry_for_region(REGION) == {
            "evaluated": 0,
            "backfilled": 0,
            "complete": True,
        }
        assert table.query.call_count == 3

        clock.monotonic_now += 1
        late = _finished("late", completed_at=_iso(NOW))
        table.query.side_effect = [_page([late]), _page([]), _page([])]
        assert store.backfill_record_expiry_for_region(REGION) == {
            "evaluated": 1,
            "backfilled": 1,
            "complete": True,
        }
        assert table.query.call_count == 6

    def test_a_sweep_with_every_status_already_visited_completes_without_reading(
        self, store: JobStore, table: MagicMock, clock: SimpleNamespace
    ) -> None:
        store._record_expiry_completed_in_sweep = {
            (REGION, status) for status in ("succeeded", "failed", "cancelled")
        }
        assert store.backfill_record_expiry_for_region(REGION)["complete"] is True
        table.query.assert_not_called()
        assert store._record_expiry_completed_in_sweep == set()
        assert store._record_expiry_next_sweep_at[REGION] == clock.monotonic_now + 24 * 60 * 60

    def test_regions_sweep_independently(
        self, store: JobStore, table: MagicMock, clock: SimpleNamespace
    ) -> None:
        table.query.return_value = _page([])
        store.backfill_record_expiry_for_region(REGION)
        store.backfill_record_expiry_for_region("eu-west-1")
        assert [
            call.kwargs["ExpressionAttributeValues"][":target_region"]
            for call in table.query.call_args_list
        ] == [REGION] * 3 + ["eu-west-1"] * 3

    def test_malformed_rows_and_cursors_cannot_write_or_loop(
        self,
        store: JobStore,
        table: MagicMock,
        clock: SimpleNamespace,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        table.query.side_effect = [
            # No ScannedCount: the rows themselves count; a cursor that is not a key ends the status.
            {"Items": [None, "not-a-record", {"status": "succeeded"}], "LastEvaluatedKey": ["x"]},
            # A page that read nothing but claims more stops the status for this call.
            _page([], scanned=0, last_key={"job_id": "stuck"}),
            _page([]),
        ]

        with caplog.at_level(logging.ERROR, logger="gco.services.template_store"):
            stats = store.backfill_record_expiry_for_region(REGION)

        assert stats == {"evaluated": 3, "backfilled": 0, "complete": False}
        assert table.query.call_count == 3
        assert store._record_expiry_cursors == {(REGION, "failed"): {"job_id": "stuck"}}
        table.update_item.assert_not_called()
        assert "Ignoring finished queue record without a job_id" in caplog.text


@pytest.fixture
def moto_jobs(monkeypatch: pytest.MonkeyPatch) -> Any:
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SESSION_TOKEN": "testing",
        "AWS_DEFAULT_REGION": "us-east-2",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CENTRAL_QUEUE_RECORD_RETENTION_DAYS", raising=False)
    with mock_aws():
        create_jobs_table(boto3.client("dynamodb", region_name="us-east-2"), "gco-jobs")
        yield boto3.resource("dynamodb", region_name="us-east-2").Table("gco-jobs")


def _moto_store() -> JobStore:
    return JobStore(table_name="gco-jobs", region="us-east-2")


class TestAgainstDynamoDB:
    """The same writes and the backfill through moto, which applies DynamoDB's expression rules."""

    def test_finishing_writes_are_accepted_and_carry_the_expiry(self, moto_jobs: Any) -> None:
        store = _moto_store()
        manifest = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "j"}}
        for job_id in ("to-cancel", "to-finish"):
            store.submit_job(job_id=job_id, manifest=manifest, target_region=REGION)
        assert "ttl" not in moto_jobs.get_item(Key={"job_id": "to-finish"})["Item"]

        assert store.cancel_job("to-cancel") is True
        claimed = store.claim_job("to-finish", REGION, "worker-a")
        assert claimed is not None
        fence = {
            "claimed_by": "worker-a",
            "claim_token": claimed["claim_token"],
            "claim_generation": claimed["claim_generation"],
        }
        assert store.transition_job(
            "to-finish",
            target_region=REGION,
            expected_status=JobStatus.CLAIMED,
            status=JobStatus.APPLYING,
            **fence,
        )
        assert "ttl" not in moto_jobs.get_item(Key={"job_id": "to-finish"})["Item"]
        assert store.transition_job(
            "to-finish",
            target_region=REGION,
            expected_status=JobStatus.APPLYING,
            status=JobStatus.FAILED,
            error="apply refused",
            workload_not_created=True,
            **fence,
        )
        assert store.record_job_failure(
            "sqs-1", target_region=REGION, namespace="gco-jobs", error="boom"
        )

        for job_id in ("to-cancel", "to-finish", "sqs-1"):
            item = moto_jobs.get_item(Key={"job_id": job_id})["Item"]
            assert int(item["ttl"]) == _epoch(item["completed_at"]) + 90 * DAY

    def test_the_backfill_writes_only_finished_records_without_one(self, moto_jobs: Any) -> None:
        now = int(datetime.now(UTC).timestamp())
        records = [
            _finished("old-succeeded", completed_at=_iso(now - 200 * DAY)),
            _finished("recent-failed", "failed", completed_at=_iso(now - 10 * DAY)),
            _finished("cancelled", "cancelled", cancelled_at=_iso(now - 20 * DAY)),
            _finished("has-one", ttl=123),
            _finished("running", "running", updated_at=_iso(now - 300 * DAY)),
            {**_finished("elsewhere", completed_at=_iso(now)), "target_region": "eu-west-1"},
        ]
        for record in records:
            moto_jobs.put_item(Item=record)

        # Two replicas sweep the same Region at once with tiny budgets: each
        # record is written once, and the losing writes are harmless.
        replicas = [_moto_store(), _moto_store()]
        sweeps: list[list[dict[str, int | bool]]] = [[], []]
        before = int(datetime.now(UTC).timestamp())
        for _ in range(6):
            for sweep, replica in zip(sweeps, replicas, strict=True):
                sweep.append(replica.backfill_record_expiry_for_region(REGION, evaluation_limit=2))
        after = int(datetime.now(UTC).timestamp())
        assert all(any(stats["complete"] for stats in sweep) for sweep in sweeps)
        assert sum(int(stats["backfilled"]) for sweep in sweeps for stats in sweep) == 3

        def ttl_of(job_id: str) -> int | None:
            value = moto_jobs.get_item(Key={"job_id": job_id})["Item"].get("ttl")
            return None if value is None else int(value)

        assert before + 7 * DAY <= ttl_of("old-succeeded") <= after + 7 * DAY
        assert ttl_of("recent-failed") == now + 80 * DAY
        assert ttl_of("cancelled") == now + 70 * DAY
        assert ttl_of("has-one") == 123
        assert ttl_of("running") is None
        assert ttl_of("elsewhere") is None
