"""Capacity-poller Lambda contracts: pooled/retried Spot Placement Scores,
spot-price and short/long Capacity Block probes, Capacity Block calls paced
under EC2's rate with refusals recorded and asked again after a day,
authoritative/unknown Region enablement, omission of failed metrics, no write
when every signal fails, successful empty Capacity Block responses kept as
real zeros, and Capacity Block alerts: one SNS message per Region for the
pairs newly offered, after a first run that records a baseline silently.

Tests for lambda/capacity-poller/handler.py -- Historical Capacity Surface
poller. Drives the env parsing, the pooled/batched/multi-capacity SPS collector
with its bounded completeness retry and throttle visibility, the
region-enablement pre-check, both probes reading every page through botocore's
real paginators against a stubbed client, the Capacity Block pacer, refusal
record and per-Region pass, and lambda_handler (write path, env guard,
isolation, and every Region probed at once through its own EC2 client, a
bounded number of spot price probes and one Capacity Block call at a time,
with one writer).
"""

import json
import logging
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber

from tests._aws import client_error
from tests._lambda_imports import load_lambda_module

# A three-member pool (the documented SPS minimum) containing the default
# watched type used across these tests.
POOL_24GB = {"name": "single-gpu-24gb", "members": ["g5.xlarge", "g5.2xlarge", "g6.xlarge"]}
CAPACITY_1 = {"target_capacity": 1, "metric_field": "spot_score"}
CAPACITY_10 = {"target_capacity": 10, "metric_field": "spot_score_at_10"}


@pytest.fixture
def handler():
    return load_lambda_module("capacity-poller")


class _ConfigLimitError(Exception):
    """Duck-typed botocore ClientError carrying MaxConfigLimitExceeded."""

    response = {"Error": {"Code": "MaxConfigLimitExceeded"}}


def _sps_response(scores_by_region):
    return {
        "SpotPlacementScores": [
            {"Region": region, "Score": score} for region, score in scores_by_region.items()
        ]
    }


class _OnePage:
    """A paginator whose single page is one call to a mocked ``describe_*``.

    ``return_value``, ``side_effect`` and ``call_args`` on the method keep
    working; following NextToken is covered with botocore's real paginators
    in ``TestRealPaginators``.
    """

    def __init__(self, method):
        self._method = method

    def paginate(self, **kwargs):
        yield self._method(**kwargs)


def _fake_ec2():
    ec2 = MagicMock()
    ec2.get_paginator.side_effect = lambda operation: _OnePage(getattr(ec2, operation))
    ec2.get_spot_placement_scores.return_value = _sps_response({"us-east-1": 7})
    ec2.describe_spot_price_history.return_value = {
        "SpotPriceHistory": [
            {"AvailabilityZone": "a", "SpotPrice": "1.0"},
            {"AvailabilityZone": "b", "SpotPrice": "2.0"},
        ],
    }
    ec2.describe_capacity_block_offerings.return_value = {
        "CapacityBlockOfferings": [{"InstanceCount": 2}, {"InstanceCount": 3}],
    }
    return ec2


def _fake_boto3(mock_table, ec2):
    fake = MagicMock()
    fake.resource.return_value.Table.return_value = mock_table
    fake.client.return_value = ec2
    return fake


def _set_env(monkeypatch):
    monkeypatch.setenv("CAPACITY_HISTORY_TABLE_NAME", "gco-capacity-history")
    monkeypatch.setenv("WATCH_INSTANCE_TYPES", "g5.xlarge")
    monkeypatch.setenv("ENABLED_REGIONS", "us-east-1")
    monkeypatch.setenv("CAPACITY_HISTORY_RETENTION_DAYS", "90")
    monkeypatch.setenv("SPOT_SCORE_TARGET_CAPACITIES", json.dumps([CAPACITY_1]))
    monkeypatch.setenv("INSTANCE_POOLS", json.dumps([POOL_24GB]))


class TestTargetCapacityParsing:
    def test_unset_defaults_to_capacity_one_spot_score(self, handler):
        assert handler._parse_target_capacities(None) == ((1, "spot_score"),)
        assert handler._parse_target_capacities("") == ((1, "spot_score"),)

    def test_valid_mapping_preserves_order(self, handler):
        raw = json.dumps(
            [
                CAPACITY_1,
                CAPACITY_10,
                {"target_capacity": 50, "metric_field": "spot_score_at_50"},
            ]
        )
        assert handler._parse_target_capacities(raw) == (
            (1, "spot_score"),
            (10, "spot_score_at_10"),
            (50, "spot_score_at_50"),
        )

    @pytest.mark.parametrize(
        "raw",
        [
            "not json",
            "{}",
            "[]",
            '["1"]',
            '[{"metric_field": "spot_score"}]',
            '[{"target_capacity": 0, "metric_field": "spot_score"}]',
            '[{"target_capacity": -1, "metric_field": "spot_score"}]',
            '[{"target_capacity": true, "metric_field": "spot_score"}]',
            '[{"target_capacity": 1, "metric_field": ""}]',
            '[{"target_capacity": 1}]',
        ],
    )
    def test_malformed_mapping_raises(self, handler, raw):
        with pytest.raises(ValueError, match=re.escape("SPOT_SCORE_TARGET_CAPACITIES ")):
            handler._parse_target_capacities(raw)


class TestInstancePoolParsing:
    def test_unset_means_no_pools(self, handler):
        assert handler._parse_instance_pools(None) == ()
        assert handler._parse_instance_pools("") == ()

    def test_valid_pools_preserve_priority_order(self, handler):
        raw = json.dumps(
            [
                {"name": "first", "members": ["a.1x", "b.1x", "c.1x"]},
                {"name": "second", "members": ["a.1x", "d.1x", "e.1x"]},
            ]
        )
        assert handler._parse_instance_pools(raw) == (
            ("first", ("a.1x", "b.1x", "c.1x")),
            ("second", ("a.1x", "d.1x", "e.1x")),
        )

    @pytest.mark.parametrize(
        "raw",
        [
            "not json",
            "{}",
            '["not-an-object"]',
            '[{"members": ["a.1x", "b.1x", "c.1x"]}]',
            '[{"name": "", "members": ["a.1x", "b.1x", "c.1x"]}]',
            '[{"name": "p"}]',
            '[{"name": "p", "members": ["a.1x", "b.1x"]}]',
            '[{"name": "p", "members": ["a.1x", "a.1x", "b.1x"]}]',
            '[{"name": "p", "members": ["a.1x", "b.1x", 3]}]',
        ],
    )
    def test_malformed_pools_raise(self, handler, raw):
        # A two-member pool (including one padded with a duplicate) would
        # silently reintroduce the depressed-score bug, so parsing fails loud.
        with pytest.raises(ValueError, match=re.escape("INSTANCE_POOLS ")):
            handler._parse_instance_pools(raw)

    def test_duplicate_pool_name_raises(self, handler):
        raw = json.dumps(
            [
                {"name": "p", "members": ["a.1x", "b.1x", "c.1x"]},
                {"name": "p", "members": ["d.1x", "e.1x", "f.1x"]},
            ]
        )
        with pytest.raises(ValueError, match="more than once"):
            handler._parse_instance_pools(raw)


class TestPoolForInstanceType:
    def test_first_pool_in_order_wins(self, handler):
        pools = (
            ("first", ("a.1x", "b.1x", "c.1x")),
            ("second", ("a.1x", "d.1x", "e.1x")),
        )
        assert handler._pool_for_instance_type(pools, "a.1x")[0] == "first"
        assert handler._pool_for_instance_type(pools, "d.1x")[0] == "second"

    def test_unpooled_type_returns_none(self, handler):
        pools = (("first", ("a.1x", "b.1x", "c.1x")),)
        assert handler._pool_for_instance_type(pools, "z.9x") is None


class TestSpotScoreCollection:
    POOLS = (("pool-a", ("a.1x", "b.1x", "c.1x")),)
    CAPACITIES = ((1, "spot_score"),)

    def test_request_carries_full_pool_and_capacity(self, handler):
        ec2 = MagicMock()
        ec2.get_spot_placement_scores.return_value = _sps_response({"us-east-1": 8})

        scores, counters = handler._collect_spot_placement_scores(
            ec2, self.POOLS, self.CAPACITIES, ["us-east-1"]
        )

        kwargs = ec2.get_spot_placement_scores.call_args.kwargs
        assert kwargs["InstanceTypes"] == ["a.1x", "b.1x", "c.1x"]
        assert len(kwargs["InstanceTypes"]) >= 3
        assert kwargs["TargetCapacity"] == 1
        assert kwargs["TargetCapacityUnitType"] == "units"
        assert kwargs["RegionNames"] == ["us-east-1"]
        assert scores[("pool-a", "us-east-1", 1)] == 8
        assert counters["requests_issued"] == 1
        assert counters["combinations_expected"] == 1
        assert counters["combinations_received"] == 1
        assert counters["combinations_missing_after_retry"] == 0

    def test_regions_are_batched_not_requested_individually(self, handler):
        regions = [f"region-{i}" for i in range(12)]
        ec2 = MagicMock()
        ec2.get_spot_placement_scores.side_effect = lambda **kwargs: _sps_response(
            dict.fromkeys(kwargs["RegionNames"], 5)
        )

        scores, counters = handler._collect_spot_placement_scores(
            ec2, self.POOLS, self.CAPACITIES, regions
        )

        # 12 regions fit in two batches at the top-10 response bound; a
        # request per region (12 calls) would waste quota, and a single
        # 12-region request could silently drop two regions.
        assert counters["requests_issued"] == 2
        sizes = [len(c.kwargs["RegionNames"]) for c in ec2.get_spot_placement_scores.call_args_list]
        assert sizes == [10, 2]
        assert all(size <= handler.SPS_REGION_BATCH_SIZE for size in sizes)
        # Every requested region appears in the merged result.
        assert {region for (_pool, region, _cap) in scores} == set(regions)
        assert counters["combinations_missing_after_retry"] == 0

    def test_multi_capacity_issues_one_request_per_pool_capacity(self, handler):
        capacities = ((1, "spot_score"), (10, "spot_score_at_10"))
        ec2 = MagicMock()
        ec2.get_spot_placement_scores.side_effect = lambda **kwargs: _sps_response(
            dict.fromkeys(kwargs["RegionNames"], 9 if kwargs["TargetCapacity"] == 1 else 4)
        )

        scores, counters = handler._collect_spot_placement_scores(
            ec2, self.POOLS, capacities, ["us-east-1"]
        )

        assert counters["requests_issued"] == 2
        assert scores[("pool-a", "us-east-1", 1)] == 9
        assert scores[("pool-a", "us-east-1", 10)] == 4

    def test_missing_regions_are_retried_and_recovered(self, handler):
        # First response drops us-west-2; the retry requests only the gap.
        ec2 = MagicMock()
        ec2.get_spot_placement_scores.side_effect = [
            _sps_response({"us-east-1": 8}),
            _sps_response({"us-west-2": 6}),
        ]

        scores, counters = handler._collect_spot_placement_scores(
            ec2, self.POOLS, self.CAPACITIES, ["us-east-1", "us-west-2"]
        )

        assert counters["requests_issued"] == 2
        retry_kwargs = ec2.get_spot_placement_scores.call_args_list[1].kwargs
        assert retry_kwargs["RegionNames"] == ["us-west-2"]
        assert scores[("pool-a", "us-east-1", 1)] == 8
        assert scores[("pool-a", "us-west-2", 1)] == 6
        assert counters["combinations_missing_after_retry"] == 0

    def test_persistent_gap_is_bounded_and_reported(self, handler):
        ec2 = MagicMock()
        ec2.get_spot_placement_scores.return_value = _sps_response({})

        scores, counters = handler._collect_spot_placement_scores(
            ec2, self.POOLS, self.CAPACITIES, ["us-east-1"]
        )

        # One request per pass, never more than SPS_MAX_ATTEMPTS passes: a
        # persistent gap cannot run the Lambda toward its timeout.
        assert counters["requests_issued"] == handler.SPS_MAX_ATTEMPTS
        assert scores == {}
        assert counters["combinations_expected"] == 1
        assert counters["combinations_received"] == 0
        assert counters["combinations_missing_after_retry"] == 1

    def test_config_limit_refusal_is_counted_and_leaves_gaps(self, handler):
        ec2 = MagicMock()
        ec2.get_spot_placement_scores.side_effect = _ConfigLimitError("refused")

        scores, counters = handler._collect_spot_placement_scores(
            ec2, self.POOLS, self.CAPACITIES, ["us-east-1"]
        )

        assert scores == {}
        # Each refused request is counted, one per bounded pass.
        assert counters["config_limit_refusals"] == handler.SPS_MAX_ATTEMPTS
        assert counters["combinations_missing_after_retry"] == 1

    def test_config_limit_refusal_is_logged_distinctly(self, handler, caplog):
        ec2 = MagicMock()
        ec2.get_spot_placement_scores.side_effect = _ConfigLimitError("refused")

        with caplog.at_level("WARNING"):
            handler._collect_spot_placement_scores(ec2, self.POOLS, self.CAPACITIES, ["us-east-1"])

        assert any("MaxConfigLimitExceeded" in record.message for record in caplog.records)

    def test_refusal_on_one_pool_does_not_block_others(self, handler):
        pools = (
            ("pool-a", ("a.1x", "b.1x", "c.1x")),
            ("pool-b", ("d.1x", "e.1x", "f.1x")),
        )

        def respond(**kwargs):
            if kwargs["InstanceTypes"] == ["a.1x", "b.1x", "c.1x"]:
                raise _ConfigLimitError("refused")
            return _sps_response(dict.fromkeys(kwargs["RegionNames"], 7))

        ec2 = MagicMock()
        ec2.get_spot_placement_scores.side_effect = respond

        scores, counters = handler._collect_spot_placement_scores(
            ec2, pools, self.CAPACITIES, ["us-east-1"]
        )

        assert ("pool-a", "us-east-1", 1) not in scores
        assert scores[("pool-b", "us-east-1", 1)] == 7
        assert counters["config_limit_refusals"] == handler.SPS_MAX_ATTEMPTS

    def test_pagination_is_followed(self, handler):
        ec2 = MagicMock()
        page_one = _sps_response({"us-east-1": 8})
        page_one["NextToken"] = "token"
        page_two = _sps_response({"us-west-2": 5})
        ec2.get_spot_placement_scores.side_effect = [page_one, page_two]

        scores, counters = handler._collect_spot_placement_scores(
            ec2, self.POOLS, self.CAPACITIES, ["us-east-1", "us-west-2"]
        )

        assert ec2.get_spot_placement_scores.call_args_list[1].kwargs["NextToken"] == "token"
        assert scores[("pool-a", "us-west-2", 1)] == 5
        assert counters["combinations_missing_after_retry"] == 0

    def test_az_level_records_and_foreign_regions_are_ignored(self, handler):
        ec2 = MagicMock()
        ec2.get_spot_placement_scores.return_value = {
            "SpotPlacementScores": [
                {"Region": "us-east-1", "AvailabilityZoneId": "use1-az1", "Score": 9},
                {"Region": "eu-west-1", "Score": 9},
                {"Region": "us-east-1", "Score": 6},
            ]
        }

        scores, _counters = handler._collect_spot_placement_scores(
            ec2, self.POOLS, self.CAPACITIES, ["us-east-1"]
        )

        assert scores == {("pool-a", "us-east-1", 1): 6}

    def test_no_pools_makes_no_requests(self, handler):
        ec2 = MagicMock()

        scores, counters = handler._collect_spot_placement_scores(
            ec2, (), self.CAPACITIES, ["us-east-1"]
        )

        ec2.get_spot_placement_scores.assert_not_called()
        assert scores == {}
        assert counters["combinations_expected"] == 0


class TestSpotPriceSummary:
    def test_mean_and_az_count(self, handler):
        ec2 = _fake_ec2()
        price, az_count = handler._spot_price_summary(ec2, "g5.xlarge")
        assert price == 1.5
        assert az_count == 2

    def test_probe_failure_is_absent_not_zero(self, handler):
        ec2 = _fake_ec2()
        ec2.describe_spot_price_history.side_effect = RuntimeError("unavailable")
        assert handler._spot_price_summary(ec2, "g5.xlarge") == (None, None)

    def test_only_the_newest_record_per_az_counts(self, handler):
        # The API returns newest-first; older duplicates for an AZ and records
        # without an AZ are ignored rather than skewing the mean or AZ count.
        ec2 = _fake_ec2()
        ec2.describe_spot_price_history.return_value = {
            "SpotPriceHistory": [
                {"AvailabilityZone": "a", "SpotPrice": "1.0"},
                {"AvailabilityZone": "a", "SpotPrice": "9.0"},
                {"SpotPrice": "5.0"},
            ],
        }
        assert handler._spot_price_summary(ec2, "g5.xlarge") == (1.0, 1)


class TestRealPaginators:
    """Both probes read every page through botocore's own paginators.

    Before, each made one call and dropped the NextToken, so an AZ, or a
    Capacity Block offering, on a later page was not counted.
    """

    @pytest.fixture
    def stubbed_ec2(self):
        client = boto3.client(
            "ec2",
            region_name="us-east-1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        with Stubber(client) as stubber:
            yield client, stubber
            stubber.assert_no_pending_responses()

    def test_spot_price_history_reads_the_later_pages(self, handler, stubbed_ec2):
        client, stubber = stubbed_ec2
        params = {
            "InstanceTypes": ["g5.xlarge"],
            "ProductDescriptions": ["Linux/UNIX"],
            "StartTime": ANY,
            "EndTime": ANY,
        }
        stubber.add_response(
            "describe_spot_price_history",
            {
                "SpotPriceHistory": [
                    {"AvailabilityZone": "us-east-1a", "SpotPrice": "1.0"},
                    {"AvailabilityZone": "us-east-1b", "SpotPrice": "2.0"},
                ],
                "NextToken": "page-2",
            },
            params,
        )
        stubber.add_response(
            "describe_spot_price_history",
            {"SpotPriceHistory": [{"AvailabilityZone": "us-east-1c", "SpotPrice": "6.0"}]},
            {**params, "NextToken": "page-2"},
        )

        assert handler._spot_price_summary(client, "g5.xlarge") == (3.0, 3)

    def test_capacity_block_offerings_reads_the_later_pages(self, handler, stubbed_ec2):
        client, stubber = stubbed_ec2
        params = {"InstanceType": "p5.48xlarge", "InstanceCount": 1, "CapacityDurationHours": 24}
        stubber.add_response(
            "describe_capacity_block_offerings",
            {"CapacityBlockOfferings": [{"InstanceCount": 2}], "NextToken": "page-2"},
            params,
        )
        stubber.add_response(
            "describe_capacity_block_offerings",
            {"CapacityBlockOfferings": [{"InstanceCount": 4}, {"InstanceCount": 1}]},
            {**params, "NextToken": "page-2"},
        )

        assert handler._capacity_block_offerings(client, "p5.48xlarge", 24) == (3, 7)

    def test_a_failure_on_a_later_page_raises_rather_than_counting_part(self, handler, stubbed_ec2):
        client, stubber = stubbed_ec2
        params = {"InstanceType": "p5.48xlarge", "InstanceCount": 1, "CapacityDurationHours": 24}
        stubber.add_response(
            "describe_capacity_block_offerings",
            {"CapacityBlockOfferings": [{"InstanceCount": 2}], "NextToken": "page-2"},
            params,
        )
        stubber.add_client_error(
            "describe_capacity_block_offerings",
            service_error_code="RequestLimitExceeded",
            expected_params={**params, "NextToken": "page-2"},
        )

        with pytest.raises(ClientError) as raised:
            handler._capacity_block_offerings(client, "p5.48xlarge", 24)
        assert handler._error_code(raised.value) == "RequestLimitExceeded"


class TestDynamoConversions:
    def test_to_decimal_only_rewrites_floats(self, handler):
        assert handler._to_decimal(1.5) == Decimal("1.5")
        assert handler._to_decimal(True) is True
        assert handler._to_decimal(7) == 7
        assert handler._to_decimal("g5.xlarge") == "g5.xlarge"

    def test_build_item_omits_absent_probe_values(self, handler):
        now = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
        item = handler._build_item(
            "g5.xlarge",
            "us-east-1",
            now,
            90,
            {},
            "single-gpu-24gb",
            None,
            None,
            None,
            None,
        )
        assert item["pk"] == "g5.xlarge#us-east-1"
        # No score was obtained, so the pool attribution is not recorded either.
        assert "spot_pool" not in item
        for absent in (
            "spot_price",
            "az_count",
            "capacity_blocks_available",
            "capacity_blocks_total",
            "capacity_blocks_long_available",
            "capacity_blocks_long_total",
        ):
            assert absent not in item


class TestErrorCode:
    def test_reads_the_botocore_shaped_code(self, handler):
        assert handler._error_code(_ConfigLimitError()) == "MaxConfigLimitExceeded"

    @pytest.mark.parametrize(
        "response",
        [None, "not a dict", {"Error": "not a dict"}, {"Error": {"Code": 404}}, {}],
    )
    def test_anything_else_is_none(self, handler, response):
        exc = RuntimeError("boom")
        if response is not None:
            exc.response = response  # type: ignore[attr-defined]
        assert handler._error_code(exc) is None


class TestCapacityBlockOfferings:
    def test_offering_and_instance_counts(self, handler):
        assert handler._capacity_block_offerings(_fake_ec2(), "g5.xlarge", 24) == (2, 5)

    def test_one_instance_at_the_given_duration_is_asked(self, handler):
        ec2 = _fake_ec2()
        handler._capacity_block_offerings(ec2, "p5.48xlarge", 168)
        assert ec2.describe_capacity_block_offerings.call_args.kwargs == {
            "InstanceType": "p5.48xlarge",
            "InstanceCount": 1,
            "CapacityDurationHours": 168,
        }

    def test_the_default_tiers_are_a_day_and_a_week(self, handler):
        # The API refused every duration of two weeks or more tried in
        # December 2026, the earlier 63-day default included.
        assert handler.DEFAULT_BLOCK_DURATION_HOURS == 24
        assert handler.DEFAULT_LONG_BLOCK_DURATION_HOURS == 168

    def test_a_probe_failure_raises_for_the_pass_to_classify(self, handler):
        ec2 = _fake_ec2()
        ec2.describe_capacity_block_offerings.side_effect = RuntimeError("unavailable")
        with pytest.raises(RuntimeError, match="unavailable"):
            handler._capacity_block_offerings(ec2, "g5.xlarge", 24)


# ---------------------------------------------------------------------------
# Capacity Block pacing and refusals
# ---------------------------------------------------------------------------

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
UNSUPPORTED = (
    "The instance type '{}' is not supported for Capacity Blocks in 'us-east-1'. "
    "Specify a compatible instance type and try again."
)
BAD_DURATION = "The duration is not valid. Specify a new duration and try again."
NOT_OFFERED = "The action DescribeCapacityBlockOfferings is not valid for this web service."


def _client_error(code, message):
    return client_error(code, message=message, operation="DescribeCapacityBlockOfferings")


def _answering_ec2(answers):
    """An EC2 fake whose Capacity Block search answers each (type, hours) from ``answers``.

    An exception in ``answers`` is raised; a pair not listed has no offerings.
    """
    ec2 = _fake_ec2()

    def offerings(**kwargs):
        answer = answers.get(
            (kwargs["InstanceType"], kwargs["CapacityDurationHours"]),
            {"CapacityBlockOfferings": []},
        )
        if isinstance(answer, Exception):
            raise answer
        return answer

    ec2.describe_capacity_block_offerings.side_effect = offerings
    return ec2


def _asked(ec2):
    return [
        (call.kwargs["InstanceType"], call.kwargs["CapacityDurationHours"])
        for call in ec2.describe_capacity_block_offerings.call_args_list
    ]


class _OpenPacer:
    """A pacer that never waits; ``limit`` caps the tokens it hands out."""

    def __init__(self, limit=None):
        self.limit = limit
        self.acquired = 0
        self.drained = 0

    def acquire(self):
        if self.limit is not None and self.acquired >= self.limit:
            return False
        self.acquired += 1
        return True

    def drain(self):
        self.drained += 1


class _Clock:
    """A fake monotonic clock; ``sleep`` records the wait and moves the clock on."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _Context:
    """A Lambda context stand-in reporting a fixed remaining time."""

    def __init__(self, remaining_ms):
        self.remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self):
        return self.remaining_ms


class TestPacer:
    """The pacer copies EC2's bucket: a burst, then one call per refilled token."""

    # A refill rate a binary float holds exactly, so the clock arithmetic is exact.
    REFILL = 0.25

    def _pacer(self, handler, clock, deadline=float("inf")):
        return handler._Pacer(
            deadline, burst=10, refill_per_second=self.REFILL, clock=clock, sleep=clock.sleep
        )

    def test_the_rate_is_ec2s_for_the_api(self, handler):
        assert (handler.CAPACITY_BLOCK_BURST, handler.CAPACITY_BLOCK_REFILL_PER_SECOND) == (
            10,
            0.15,
        )

    def test_the_burst_goes_at_once_then_one_call_per_refill(self, handler):
        clock = _Clock()
        pacer = self._pacer(handler, clock)
        assert all(pacer.acquire() for _ in range(10))
        assert clock.sleeps == []
        assert pacer.acquire()
        assert pacer.acquire()
        assert clock.sleeps == [4.0, 4.0]

    def test_tokens_refill_with_time_up_to_the_burst(self, handler):
        clock = _Clock()
        pacer = self._pacer(handler, clock)
        assert all(pacer.acquire() for _ in range(10))
        clock.now += 8.0
        assert pacer.acquire()
        assert pacer.acquire()
        assert clock.sleeps == []
        # An idle hour refills the bucket to its burst and no further.
        clock.now += 3600
        assert all(pacer.acquire() for _ in range(10))
        assert clock.sleeps == []
        assert pacer.acquire()
        assert clock.sleeps == [4.0]

    def test_a_token_due_after_the_deadline_is_refused_without_sleeping(self, handler):
        clock = _Clock()
        pacer = self._pacer(handler, clock, deadline=clock.now + 3.0)
        assert all(pacer.acquire() for _ in range(10))
        assert pacer.acquire() is False
        assert clock.sleeps == []

    def test_nothing_is_handed_out_past_the_deadline(self, handler):
        clock = _Clock()
        assert self._pacer(handler, clock, deadline=clock.now - 1).acquire() is False

    def test_a_drained_bucket_waits_for_the_next_refill(self, handler):
        clock = _Clock()
        pacer = self._pacer(handler, clock)
        assert pacer.acquire()
        pacer.drain()
        assert pacer.acquire()
        assert clock.sleeps == [4.0]


class TestCapacityBlockDeadline:
    @pytest.mark.parametrize(
        ("context", "budget"),
        [
            (None, 14 * 60 - 60),
            (_Context(600_000), 540),
            # Less time left than the margin: the passes stop at once.
            (_Context(30_000), 0),
            # Not a number (a bare mock, a bool): assume the full run.
            (_Context("soon"), 14 * 60 - 60),
            (_Context(True), 14 * 60 - 60),
            (MagicMock(), 14 * 60 - 60),
        ],
    )
    def test_the_passes_stop_a_margin_before_the_timeout(self, handler, context, budget):
        before = time.monotonic()
        deadline = handler._capacity_block_deadline(context)
        after = time.monotonic()
        assert before + budget <= deadline <= after + budget


class TestRecentlyRefused:
    @pytest.mark.parametrize(
        ("refused_at", "recent"),
        [
            (None, False),
            (NOW.isoformat(), True),
            ((NOW - timedelta(hours=23)).isoformat(), True),
            ((NOW - timedelta(days=1)).isoformat(), False),
            ((NOW - timedelta(days=3)).isoformat(), False),
            # A refusal time in the future, unparseable, or without a zone
            # (which cannot be compared) is asked again.
            ((NOW + timedelta(hours=1)).isoformat(), False),
            ("not a time", False),
            ("2026-12-16T11:00:00", False),
        ],
    )
    def test_only_a_refusal_younger_than_a_day_is_recent(self, handler, refused_at, recent):
        refused = {} if refused_at is None else {"p5.48xlarge#24": refused_at}
        assert handler._recently_refused(refused, "p5.48xlarge#24", NOW) is recent


class TestRefusalRecord:
    KEY = {"pk": "_capacity-block-refusals#us-east-1", "sk": "capacity-block-refusals"}

    def test_a_saved_record_loads_back(self, handler):
        table = MagicMock()
        handler._save_refusals(table, "us-east-1", {"g5.xlarge#24": NOW.isoformat()}, NOW, 90)
        item = table.put_item.call_args.kwargs["Item"]
        assert item == {
            **self.KEY,
            "refused": {"g5.xlarge#24": NOW.isoformat()},
            "updated_at": NOW.isoformat(),
            "ttl": int((NOW + timedelta(days=90)).timestamp()),
        }
        # No instance_type attribute, so the by-timestamp index leaves it out.
        assert "instance_type" not in item

        table.get_item.return_value = {"Item": item}
        assert handler._load_refusals(table, "us-east-1") == {"g5.xlarge#24": NOW.isoformat()}
        assert table.get_item.call_args.kwargs == {"Key": self.KEY}

    @pytest.mark.parametrize(
        "response",
        [{}, {"Item": {}}, {"Item": {"refused": "g5.xlarge#24"}}, {"Item": "x"}, "x"],
    )
    def test_a_missing_or_malformed_record_reads_as_no_refusals(self, handler, response):
        table = MagicMock()
        table.get_item.return_value = response
        assert handler._load_refusals(table, "us-east-1") == {}

    def test_a_refusal_time_that_is_not_a_string_is_dropped(self, handler):
        table = MagicMock()
        table.get_item.return_value = {
            "Item": {"refused": {"a.xlarge#24": NOW.isoformat(), "b.xlarge#24": 7}}
        }
        assert handler._load_refusals(table, "us-east-1") == {"a.xlarge#24": NOW.isoformat()}

    def test_a_read_failure_reads_as_no_refusals_and_warns(self, handler, caplog):
        table = MagicMock()
        table.get_item.side_effect = RuntimeError("table unreachable")
        with caplog.at_level(logging.WARNING):
            assert handler._load_refusals(table, "us-east-1") == {}
        assert "table unreachable" in caplog.text


class TestCapacityBlockPass:
    DURATIONS = (24, 168)

    def _run(self, handler, ec2, types, refused=None, pacer=None):
        return handler._capacity_block_pass(
            ec2,
            "us-east-1",
            list(types),
            self.DURATIONS,
            dict(refused or {}),
            NOW,
            pacer or _OpenPacer(),
        )

    def test_every_pair_is_asked_in_watch_order(self, handler):
        ec2 = _answering_ec2(
            {("p5.48xlarge", 24): {"CapacityBlockOfferings": [{"InstanceCount": 4}]}}
        )
        results, refused, counters = self._run(handler, ec2, ("p5.48xlarge", "p5en.48xlarge"))

        assert _asked(ec2) == [
            ("p5.48xlarge", 24),
            ("p5.48xlarge", 168),
            ("p5en.48xlarge", 24),
            ("p5en.48xlarge", 168),
        ]
        assert results == {
            ("p5.48xlarge", 24): (1, 4),
            ("p5.48xlarge", 168): (0, 0),
            ("p5en.48xlarge", 24): (0, 0),
            ("p5en.48xlarge", 168): (0, 0),
        }
        assert refused == {}
        assert counters == {
            "calls": 4,
            "refused": 0,
            "skipped_refused": 0,
            "throttled": 0,
            "deferred": 0,
            "failed": 0,
        }

    def test_a_type_the_region_does_not_offer_is_refused_at_every_duration(self, handler):
        ec2 = _answering_ec2(
            {
                ("g5.xlarge", 24): _client_error(
                    "InvalidParameterValue", UNSUPPORTED.format("g5.xlarge")
                )
            }
        )
        results, refused, counters = self._run(handler, ec2, ("g5.xlarge", "p5.48xlarge"))

        # One call refuses the type; its long tier is not asked.
        assert _asked(ec2) == [("g5.xlarge", 24), ("p5.48xlarge", 24), ("p5.48xlarge", 168)]
        assert refused == {"g5.xlarge#24": NOW.isoformat(), "g5.xlarge#168": NOW.isoformat()}
        assert set(results) == {("p5.48xlarge", 24), ("p5.48xlarge", 168)}
        assert (counters["calls"], counters["refused"], counters["skipped_refused"]) == (3, 1, 1)

    def test_a_refused_duration_is_refused_for_its_pair_alone(self, handler):
        ec2 = _answering_ec2(
            {("p5.48xlarge", 168): _client_error("InvalidParameterValue", BAD_DURATION)}
        )
        results, refused, counters = self._run(handler, ec2, ("p5.48xlarge",))

        assert refused == {"p5.48xlarge#168": NOW.isoformat()}
        assert set(results) == {("p5.48xlarge", 24)}
        assert (counters["calls"], counters["refused"]) == (2, 1)

    def test_a_region_without_capacity_blocks_is_refused_after_one_call(self, handler):
        ec2 = _answering_ec2({("g5.xlarge", 24): _client_error("InvalidAction", NOT_OFFERED)})
        results, refused, counters = self._run(handler, ec2, ("g5.xlarge", "p5.48xlarge"))

        assert _asked(ec2) == [("g5.xlarge", 24)]
        assert (results, refused) == ({}, {"*": NOW.isoformat()})
        assert counters == {
            "calls": 1,
            "refused": 1,
            "skipped_refused": 3,
            "throttled": 0,
            "deferred": 0,
            "failed": 0,
        }

    def test_a_recent_refusal_is_skipped_and_kept(self, handler):
        earlier = (NOW - timedelta(hours=6)).isoformat()
        recorded = {"g5.xlarge#24": earlier, "g5.xlarge#168": earlier}
        ec2 = _answering_ec2({})
        results, refused, counters = self._run(handler, ec2, ("g5.xlarge",), refused=recorded)

        ec2.describe_capacity_block_offerings.assert_not_called()
        assert (results, refused) == ({}, recorded)
        assert counters["skipped_refused"] == 2

    def test_a_recent_region_refusal_skips_every_pair(self, handler):
        recorded = {"*": (NOW - timedelta(hours=6)).isoformat()}
        ec2 = _answering_ec2({})
        _results, refused, counters = self._run(
            handler, ec2, ("g5.xlarge", "p5.48xlarge"), refused=recorded
        )

        ec2.describe_capacity_block_offerings.assert_not_called()
        assert refused == recorded
        assert counters["skipped_refused"] == 4

    def test_a_day_old_refusal_is_asked_again_after_the_other_pairs(self, handler):
        day_old = (NOW - timedelta(days=1)).isoformat()
        ec2 = _answering_ec2(
            {("g5.xlarge", 168): _client_error("InvalidParameterValue", BAD_DURATION)}
        )
        results, refused, _counters = self._run(
            handler,
            ec2,
            ("g5.xlarge", "p5.48xlarge"),
            refused={"g5.xlarge#24": day_old, "g5.xlarge#168": day_old},
        )

        # Pairs with no refusal on record go first, then the rechecks.
        assert _asked(ec2) == [
            ("p5.48xlarge", 24),
            ("p5.48xlarge", 168),
            ("g5.xlarge", 24),
            ("g5.xlarge", 168),
        ]
        # The pair that answered is cleared; the one refused again is restamped.
        assert refused == {"g5.xlarge#168": NOW.isoformat()}
        assert ("g5.xlarge", 24) in results

    def test_an_answer_clears_a_day_old_region_refusal(self, handler):
        ec2 = _answering_ec2({})
        _results, refused, counters = self._run(
            handler, ec2, ("p5.48xlarge",), refused={"*": (NOW - timedelta(days=2)).isoformat()}
        )
        assert refused == {}
        assert counters["calls"] == 2

    def test_a_throttled_pair_is_asked_once_more_after_the_others(self, handler):
        throttles = [_client_error("RequestLimitExceeded", "Request limit exceeded.")]

        def offerings(**kwargs):
            pair = (kwargs["InstanceType"], kwargs["CapacityDurationHours"])
            if pair == ("p5.48xlarge", 24) and throttles:
                raise throttles.pop()
            return {"CapacityBlockOfferings": []}

        ec2 = _fake_ec2()
        ec2.describe_capacity_block_offerings.side_effect = offerings
        pacer = _OpenPacer()
        results, refused, counters = self._run(
            handler, ec2, ("p5.48xlarge", "p5en.48xlarge"), pacer=pacer
        )

        assert _asked(ec2) == [
            ("p5.48xlarge", 24),
            ("p5.48xlarge", 168),
            ("p5en.48xlarge", 24),
            ("p5en.48xlarge", 168),
            ("p5.48xlarge", 24),
        ]
        assert len(results) == 4
        assert refused == {}
        # The throttle told the pacer EC2's bucket is empty.
        assert pacer.drained == 1
        assert (counters["calls"], counters["throttled"], counters["failed"]) == (5, 1, 0)

    def test_a_second_throttle_or_another_failure_is_not_recorded(self, handler, caplog):
        ec2 = _answering_ec2(
            {
                ("p5.48xlarge", 24): _client_error(
                    "RequestLimitExceeded", "Request limit exceeded."
                ),
                ("p5.48xlarge", 168): RuntimeError("connection reset"),
            }
        )
        with caplog.at_level(logging.WARNING):
            results, refused, counters = self._run(handler, ec2, ("p5.48xlarge",))

        assert (results, refused) == ({}, {})
        assert (counters["calls"], counters["throttled"], counters["failed"]) == (3, 2, 2)
        assert counters["refused"] == 0
        assert "p5.48xlarge in us-east-1 (24h)" in caplog.text
        assert "RequestLimitExceeded" in caplog.text
        assert "connection reset" in caplog.text

    def test_pairs_the_pacer_has_no_time_for_are_deferred(self, handler):
        ec2 = _answering_ec2({})
        results, _refused, counters = self._run(
            handler, ec2, ("p5.48xlarge", "p5en.48xlarge"), pacer=_OpenPacer(limit=3)
        )
        assert len(_asked(ec2)) == len(results) == 3
        assert (counters["calls"], counters["deferred"]) == (3, 1)

    def test_refusals_of_pairs_no_longer_polled_are_dropped(self, handler):
        earlier = (NOW - timedelta(hours=1)).isoformat()
        recorded = {"g5.xlarge#24": earlier, "g5.xlarge#1512": earlier, "trn1.2xlarge#24": earlier}
        _results, refused, _counters = self._run(
            handler, _answering_ec2({}), ("g5.xlarge",), refused=recorded
        )
        assert refused == {"g5.xlarge#24": earlier}

    def test_the_recorded_refusals_are_left_untouched(self, handler):
        # The handler compares the pass's refusals with the recorded ones to
        # decide whether to write, so the pass must return a new dict.
        recorded = {"g5.xlarge#24": (NOW - timedelta(days=2)).isoformat()}
        snapshot = dict(recorded)
        _results, refused, _counters = handler._capacity_block_pass(
            _answering_ec2({}), "us-east-1", ["g5.xlarge"], (24,), recorded, NOW, _OpenPacer()
        )
        assert refused == {}
        assert recorded == snapshot


class TestLambdaHandler:
    def test_writes_one_item(self, handler, monkeypatch):
        _set_env(monkeypatch)
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            result = handler.lambda_handler({}, None)
        assert result["written"] == 1
        assert result["errors"] == 0
        mock_table.put_item.assert_called_once()
        item = mock_table.put_item.call_args.kwargs["Item"]
        assert item["pk"] == "g5.xlarge#us-east-1"
        assert item["spot_score"] == 7
        # The score was requested for the whole pool, and the snapshot says so.
        assert item["spot_pool"] == "single-gpu-24gb"
        sps_kwargs = ec2.get_spot_placement_scores.call_args.kwargs
        assert sps_kwargs["InstanceTypes"] == POOL_24GB["members"]
        assert item["spot_price"] == Decimal("1.5")
        assert item["az_count"] == 2
        assert item["capacity_blocks_available"] == 2
        assert item["capacity_blocks_total"] == 5
        # Long-duration tier is on by default (7 days) and probed separately.
        assert item["capacity_blocks_long_available"] == 2
        assert item["capacity_blocks_long_total"] == 5
        assert ec2.describe_capacity_block_offerings.call_count == 2
        durations = {
            c.kwargs["CapacityDurationHours"]
            for c in ec2.describe_capacity_block_offerings.call_args_list
        }
        assert durations == {24, handler.DEFAULT_LONG_BLOCK_DURATION_HOURS}
        assert isinstance(item["ttl"], int)

    def test_successful_empty_capacity_block_response_writes_real_zeros(self, handler, monkeypatch):
        _set_env(monkeypatch)
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        ec2.describe_capacity_block_offerings.return_value = {"CapacityBlockOfferings": []}
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            result = handler.lambda_handler({}, None)

        assert result["written"] == 1
        assert result["errors"] == 0
        item = mock_table.put_item.call_args.kwargs["Item"]
        assert item["capacity_blocks_available"] == 0
        assert item["capacity_blocks_total"] == 0
        assert item["capacity_blocks_long_available"] == 0
        assert item["capacity_blocks_long_total"] == 0

    def test_successful_empty_spot_history_writes_zero_az_signal(self, handler, monkeypatch):
        _set_env(monkeypatch)
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        ec2.get_spot_placement_scores.side_effect = RuntimeError("scores unavailable")
        ec2.describe_spot_price_history.return_value = {"SpotPriceHistory": []}
        ec2.describe_capacity_block_offerings.side_effect = RuntimeError("blocks unavailable")
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            result = handler.lambda_handler({}, None)

        assert result["written"] == 1
        assert result["errors"] == 0
        item = mock_table.put_item.call_args.kwargs["Item"]
        assert item["az_count"] == 0
        assert "spot_price" not in item
        assert "capacity_blocks_available" not in item
        assert "capacity_blocks_total" not in item

    def test_multi_capacity_scores_land_in_their_fields(self, handler, monkeypatch):
        _set_env(monkeypatch)
        monkeypatch.setenv("SPOT_SCORE_TARGET_CAPACITIES", json.dumps([CAPACITY_1, CAPACITY_10]))
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        ec2.get_spot_placement_scores.side_effect = lambda **kwargs: _sps_response(
            {"us-east-1": 9 if kwargs["TargetCapacity"] == 1 else 4}
        )
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            result = handler.lambda_handler({}, None)
        item = mock_table.put_item.call_args.kwargs["Item"]
        assert item["spot_score"] == 9
        assert item["spot_score_at_10"] == 4
        assert item["spot_pool"] == "single-gpu-24gb"
        assert result["sps"]["target_capacities"] == [1, 10]
        assert result["sps"]["combinations_expected"] == 2
        assert result["sps"]["combinations_received"] == 2

    def test_unpooled_watch_type_gets_no_score_and_no_sps_request(self, handler, monkeypatch):
        _set_env(monkeypatch)
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", "trn1.2xlarge")
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            result = handler.lambda_handler({}, None)
        # No pool contains the watched type: a single-type request is a
        # known-invalid measurement, so none is made at all.
        ec2.get_spot_placement_scores.assert_not_called()
        item = mock_table.put_item.call_args.kwargs["Item"]
        assert "spot_score" not in item
        assert "spot_pool" not in item
        assert item["spot_price"] == Decimal("1.5")
        assert item["capacity_blocks_available"] == 2
        assert result["sps"]["unpooled_watch_types"] == 1
        assert result["sps"]["combinations_expected"] == 0

    def test_config_limit_refusal_omits_fields_and_is_counted(self, handler, monkeypatch):
        _set_env(monkeypatch)
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        ec2.get_spot_placement_scores.side_effect = _ConfigLimitError("refused")
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            result = handler.lambda_handler({}, None)
        # The snapshot is still written (price and Capacity Blocks are real
        # signals) but carries no score field and no pool attribution.
        item = mock_table.put_item.call_args.kwargs["Item"]
        assert "spot_score" not in item
        assert "spot_pool" not in item
        assert item["spot_price"] == Decimal("1.5")
        assert result["sps"]["config_limit_refusals"] == handler.SPS_MAX_ATTEMPTS
        assert result["sps"]["combinations_missing_after_retry"] == 1
        assert result["written"] == 1

    def test_not_enabled_region_is_skipped_counted_and_unwritten(self, handler, monkeypatch):
        _set_env(monkeypatch)
        monkeypatch.setenv("ENABLED_REGIONS", "us-east-1,eu-bad-1")
        mock_table = MagicMock()
        ec2 = _fake_ec2()

        def probe(**kwargs):
            region = kwargs["RegionNames"][0]
            status = "not-opted-in" if region == "eu-bad-1" else "opted-in"
            return {"Regions": [{"RegionName": region, "OptInStatus": status}]}

        ec2.describe_regions.side_effect = probe
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            result = handler.lambda_handler({}, None)

        assert result["regions_polled"] == ["us-east-1"]
        assert result["regions_skipped_not_enabled"] == ["eu-bad-1"]
        assert result["regions_enablement_unknown"] == []
        # No snapshot was written for the skipped region and SPS never
        # requested it.
        written_pks = [c.kwargs["Item"]["pk"] for c in mock_table.put_item.call_args_list]
        assert written_pks == ["g5.xlarge#us-east-1"]
        for call in ec2.get_spot_placement_scores.call_args_list:
            assert "eu-bad-1" not in call.kwargs["RegionNames"]

    def test_unauthorized_probe_fails_open_and_polls_the_region(self, handler, monkeypatch, caplog):
        # Discovered live: without ec2:DescribeRegions the probe raised
        # UnauthorizedOperation for every region and the poller wrote zero
        # snapshots account-wide. An endpoint that rejects the probe for lack
        # of permission has already accepted the credentials, so the region
        # is enabled; the poller must poll it and name the missing grant.
        _set_env(monkeypatch)
        mock_table = MagicMock()
        ec2 = _fake_ec2()

        class _UnauthorizedError(Exception):
            response = {"Error": {"Code": "UnauthorizedOperation"}}

        ec2.describe_regions.side_effect = _UnauthorizedError("no ec2:DescribeRegions")
        with (
            caplog.at_level("WARNING"),
            patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)),
        ):
            result = handler.lambda_handler({}, None)

        assert result["regions_polled"] == ["us-east-1"]
        assert result["regions_skipped_not_enabled"] == []
        assert result["regions_enablement_unknown"] == ["us-east-1"]
        assert result["written"] == 1
        assert any("ec2:DescribeRegions" in record.message for record in caplog.records)

    def test_transient_probe_failure_is_unknown_and_still_polled(
        self, handler, monkeypatch, caplog
    ):
        _set_env(monkeypatch)
        mock_table = MagicMock()
        ec2 = _fake_ec2()

        class _Throttled(Exception):
            response = {"Error": {"Code": "ThrottlingException"}}

        ec2.describe_regions.side_effect = _Throttled("retry later")
        with (
            caplog.at_level("WARNING"),
            patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)),
        ):
            result = handler.lambda_handler({}, None)

        assert result["regions_polled"] == ["us-east-1"]
        assert result["regions_skipped_not_enabled"] == []
        assert result["regions_enablement_unknown"] == ["us-east-1"]
        assert result["written"] == 1
        assert any("ThrottlingException" in record.message for record in caplog.records)

    def test_unknown_region_all_signal_failures_skip_history_write(
        self, handler, monkeypatch, caplog
    ):
        _set_env(monkeypatch)
        mock_table = MagicMock()
        ec2 = _fake_ec2()

        class _Throttled(Exception):
            response = {"Error": {"Code": "ThrottlingException"}}

        ec2.describe_regions.side_effect = _Throttled("discovery unavailable")
        ec2.get_spot_placement_scores.side_effect = RuntimeError("scores unavailable")
        ec2.describe_spot_price_history.side_effect = RuntimeError("prices unavailable")
        ec2.describe_capacity_block_offerings.side_effect = RuntimeError("blocks unavailable")
        with (
            caplog.at_level("WARNING"),
            patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)),
        ):
            result = handler.lambda_handler({}, None)

        assert result["regions_enablement_unknown"] == ["us-east-1"]
        assert result["written"] == 0
        assert result["errors"] == 1
        mock_table.put_item.assert_not_called()
        assert any("skipping history write" in record.message for record in caplog.records)

    def test_unknown_region_partial_success_omits_failed_capacity_metrics(
        self, handler, monkeypatch
    ):
        _set_env(monkeypatch)
        mock_table = MagicMock()
        ec2 = _fake_ec2()

        class _Throttled(Exception):
            response = {"Error": {"Code": "ThrottlingException"}}

        ec2.describe_regions.side_effect = _Throttled("discovery unavailable")
        ec2.get_spot_placement_scores.side_effect = RuntimeError("scores unavailable")
        ec2.describe_capacity_block_offerings.side_effect = RuntimeError("blocks unavailable")
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            result = handler.lambda_handler({}, None)

        assert result["written"] == 1
        assert result["errors"] == 0
        item = mock_table.put_item.call_args.kwargs["Item"]
        assert item["spot_price"] == Decimal("1.5")
        assert item["az_count"] == 2
        assert "capacity_blocks_available" not in item
        assert "capacity_blocks_total" not in item
        assert "capacity_blocks_long_available" not in item
        assert "capacity_blocks_long_total" not in item

    def test_missing_opt_in_status_is_unknown_and_still_polled(self, handler, monkeypatch, caplog):
        _set_env(monkeypatch)
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        ec2.describe_regions.return_value = {"Regions": [{"RegionName": "us-east-1"}]}

        with (
            caplog.at_level("WARNING"),
            patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)),
        ):
            result = handler.lambda_handler({}, None)

        assert result["regions_polled"] == ["us-east-1"]
        assert result["regions_skipped_not_enabled"] == []
        assert result["regions_enablement_unknown"] == ["us-east-1"]
        assert result["written"] == 1
        assert any("unknown OptInStatus None" in record.message for record in caplog.records)

    def test_structured_summary_reports_sps_counters(self, handler, monkeypatch):
        _set_env(monkeypatch)
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            result = handler.lambda_handler({}, None)
        sps = result["sps"]
        assert sps["requests_issued"] == 1
        assert sps["combinations_expected"] == 1
        assert sps["combinations_received"] == 1
        assert sps["combinations_missing_after_retry"] == 0
        assert sps["config_limit_refusals"] == 0
        assert sps["pools"] == 1
        assert result["regions_skipped_not_enabled"] == []

    def test_long_probe_disabled_omits_long_fields(self, handler, monkeypatch):
        _set_env(monkeypatch)
        monkeypatch.setenv("CAPACITY_BLOCK_LONG_DURATION_HOURS", "0")
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            handler.lambda_handler({}, None)
        item = mock_table.put_item.call_args.kwargs["Item"]
        assert "capacity_blocks_long_available" not in item
        assert "capacity_blocks_long_total" not in item
        # Only the short probe runs when the long probe is disabled.
        assert ec2.describe_capacity_block_offerings.call_count == 1

    def test_long_probe_reused_when_equal_to_short(self, handler, monkeypatch):
        _set_env(monkeypatch)
        monkeypatch.setenv("CAPACITY_BLOCK_DURATION_HOURS", "24")
        monkeypatch.setenv("CAPACITY_BLOCK_LONG_DURATION_HOURS", "24")
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            handler.lambda_handler({}, None)
        item = mock_table.put_item.call_args.kwargs["Item"]
        # Long fields mirror the short tier without a second API call.
        assert item["capacity_blocks_long_available"] == item["capacity_blocks_available"]
        assert item["capacity_blocks_long_total"] == item["capacity_blocks_total"]
        assert ec2.describe_capacity_block_offerings.call_count == 1

    def test_custom_long_duration_probed_separately(self, handler, monkeypatch):
        _set_env(monkeypatch)
        monkeypatch.setenv("CAPACITY_BLOCK_LONG_DURATION_HOURS", "672")  # 28 days
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            handler.lambda_handler({}, None)
        durations = {
            c.kwargs["CapacityDurationHours"]
            for c in ec2.describe_capacity_block_offerings.call_args_list
        }
        assert durations == {24, 672}

    def test_empty_watch_lists_warn_and_poll_nothing(self, handler, monkeypatch, caplog):
        _set_env(monkeypatch)
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", "")
        monkeypatch.setenv("ENABLED_REGIONS", " , ")
        mock_table = MagicMock()
        ec2 = _fake_ec2()
        with (
            caplog.at_level(logging.WARNING),
            patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)),
        ):
            result = handler.lambda_handler({}, None)
        assert "WATCH_INSTANCE_TYPES is empty" in caplog.text
        assert "ENABLED_REGIONS is empty" in caplog.text
        assert result["written"] == 0
        assert result["errors"] == 0
        assert result["regions_polled"] == []
        mock_table.put_item.assert_not_called()
        ec2.get_spot_placement_scores.assert_not_called()

    def test_missing_table_name_raises(self, handler, monkeypatch):
        monkeypatch.delenv("CAPACITY_HISTORY_TABLE_NAME", raising=False)
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", "g5.xlarge")
        monkeypatch.setenv("ENABLED_REGIONS", "us-east-1")
        with pytest.raises(
            ValueError,
            match=re.escape("CAPACITY_HISTORY_TABLE_NAME environment variable is required"),
        ):
            handler.lambda_handler({}, None)

    def test_malformed_pool_env_raises(self, handler, monkeypatch):
        _set_env(monkeypatch)
        monkeypatch.setenv("INSTANCE_POOLS", '[{"name": "tiny", "members": ["a.1x", "b.1x"]}]')
        with pytest.raises(ValueError, match="tiny"):
            handler.lambda_handler({}, None)

    def test_put_item_error_is_isolated(self, handler, monkeypatch):
        _set_env(monkeypatch)
        mock_table = MagicMock()
        mock_table.put_item.side_effect = Exception("boom")
        ec2 = _fake_ec2()
        with patch.object(handler, "boto3", _fake_boto3(mock_table, ec2)):
            result = handler.lambda_handler({}, None)
        assert result["errors"] == 1
        assert result["written"] == 0


class TestCapacityBlocksInTheHandler:
    """The handler reads each Region's refusals, paces its pass, and records what changed."""

    def _run(self, handler, monkeypatch, ec2, table, context=None):
        _set_env(monkeypatch)
        with patch.object(handler, "boto3", _fake_boto3(table, ec2)):
            return handler.lambda_handler({}, context)

    def test_a_new_refusal_is_recorded_beside_the_snapshot(self, handler, monkeypatch):
        table = MagicMock()
        table.get_item.return_value = {}
        ec2 = _fake_ec2()
        ec2.describe_capacity_block_offerings.side_effect = _client_error(
            "InvalidParameterValue", UNSUPPORTED.format("g5.xlarge")
        )
        result = self._run(handler, monkeypatch, ec2, table)

        record, snapshot = (call.kwargs["Item"] for call in table.put_item.call_args_list)
        assert record["pk"] == "_capacity-block-refusals#us-east-1"
        assert set(record["refused"]) == {"g5.xlarge#24", "g5.xlarge#168"}
        assert snapshot["pk"] == "g5.xlarge#us-east-1"
        assert not [field for field in snapshot if field.startswith("capacity_blocks_")]
        # The record is not a snapshot.
        assert (result["written"], result["errors"]) == (1, 0)
        assert result["capacity_blocks"] == {
            "calls": 1,
            "refused": 1,
            "skipped_refused": 1,
            "throttled": 0,
            "deferred": 0,
            "failed": 0,
            "durations_hours": [24, 168],
            "regions_not_offered": [],
        }

    def test_a_recorded_refusal_saves_its_calls_and_is_not_rewritten(self, handler, monkeypatch):
        earlier = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        table = MagicMock()
        table.get_item.return_value = {
            "Item": {"refused": {"g5.xlarge#24": earlier, "g5.xlarge#168": earlier}}
        }
        ec2 = _fake_ec2()
        result = self._run(handler, monkeypatch, ec2, table)

        ec2.describe_capacity_block_offerings.assert_not_called()
        # Only the snapshot is written; the unchanged record is left alone.
        (call,) = table.put_item.call_args_list
        assert call.kwargs["Item"]["pk"] == "g5.xlarge#us-east-1"
        assert result["capacity_blocks"]["skipped_refused"] == 2

    def test_a_region_without_capacity_blocks_is_reported(self, handler, monkeypatch):
        table = MagicMock()
        ec2 = _fake_ec2()
        ec2.describe_capacity_block_offerings.side_effect = _client_error(
            "InvalidAction", NOT_OFFERED
        )
        result = self._run(handler, monkeypatch, ec2, table)

        assert result["capacity_blocks"]["regions_not_offered"] == ["us-east-1"]
        assert ec2.describe_capacity_block_offerings.call_count == 1
        assert result["written"] == 1

    def test_a_failed_record_write_is_logged_and_the_snapshots_still_land(
        self, handler, monkeypatch, caplog
    ):
        def put_item(Item):
            if Item["pk"].startswith("_"):
                raise RuntimeError("record write refused")

        table = MagicMock()
        table.put_item.side_effect = put_item
        ec2 = _fake_ec2()
        ec2.describe_capacity_block_offerings.side_effect = _client_error(
            "InvalidParameterValue", BAD_DURATION
        )
        with caplog.at_level(logging.WARNING):
            result = self._run(handler, monkeypatch, ec2, table)

        assert (result["written"], result["errors"]) == (1, 0)
        assert "could not record the Capacity Block refusals for us-east-1" in caplog.text

    def test_a_crashed_pass_leaves_only_the_capacity_block_fields_absent(
        self, handler, monkeypatch, caplog
    ):
        def crash(*_args):
            raise RuntimeError("pass crashed")

        monkeypatch.setattr(handler, "_capacity_block_pass", crash)
        table = MagicMock()
        with caplog.at_level(logging.ERROR):
            result = self._run(handler, monkeypatch, _fake_ec2(), table)

        assert (result["written"], result["errors"]) == (1, 0)
        item = table.put_item.call_args.kwargs["Item"]
        assert item["spot_price"] == Decimal("1.5")
        assert not [field for field in item if field.startswith("capacity_blocks_")]
        assert "the Capacity Block pass for us-east-1 failed" in caplog.text

    def test_each_region_is_paced_at_ec2s_rate_within_the_contexts_time(self, handler, monkeypatch):
        made = []
        real_pacer = handler._Pacer

        def recording_pacer(deadline, **rate):
            made.append((deadline, rate))
            return real_pacer(deadline, **rate)

        monkeypatch.setattr(handler, "_Pacer", recording_pacer)
        before = time.monotonic()
        self._run(handler, monkeypatch, _fake_ec2(), MagicMock(), context=_Context(600_000))
        after = time.monotonic()

        ((deadline, rate),) = made
        assert rate == {"burst": 10, "refill_per_second": 0.15}
        assert before + 540 <= deadline <= after + 540

    def test_a_context_with_no_time_left_defers_every_pair(self, handler, monkeypatch):
        # Less time is left than the margin, and with no burst the first token
        # is 6.7 s away, after the deadline: nothing is asked, and the pairs
        # wait for the next run.
        monkeypatch.setattr(handler, "CAPACITY_BLOCK_BURST", 0)
        table = MagicMock()
        ec2 = _fake_ec2()
        result = self._run(handler, monkeypatch, ec2, table, context=_Context(30_000))

        ec2.describe_capacity_block_offerings.assert_not_called()
        assert result["capacity_blocks"]["deferred"] == 2
        assert result["written"] == 1


# ---------------------------------------------------------------------------
# Phase 3 across Regions
# ---------------------------------------------------------------------------


class TestParallelRegions:
    """Phase 3 probes every Region at once: ``PROBES_PER_REGION`` spot price
    probes and one Capacity Block call at a time per Region."""

    REGIONS = ("us-east-1", "us-west-2", "eu-west-1")
    TYPES = ("g5.xlarge", "g6.xlarge")

    def _env(self, monkeypatch, regions=REGIONS, types=TYPES):
        _set_env(monkeypatch)
        monkeypatch.setenv("ENABLED_REGIONS", ",".join(regions))
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", ",".join(types))

    @staticmethod
    def _boto3(regions):
        """A boto3 whose EC2 client is new for every Region, as in AWS; one table."""
        default = _fake_ec2()
        default.describe_regions.side_effect = lambda **kwargs: {
            "Regions": [{"RegionName": kwargs["RegionNames"][0], "OptInStatus": "opted-in"}]
        }
        clients = {region: _fake_ec2() for region in regions}
        table = MagicMock()
        fake = MagicMock()
        fake.client.side_effect = lambda _service, region_name=None: clients.get(
            region_name, default
        )
        fake.resource.return_value.Table.return_value = table
        return fake, clients, table

    def test_each_region_is_probed_through_its_own_client_and_written_in_order(
        self, handler, monkeypatch
    ):
        self._env(monkeypatch)
        fake, clients, table = self._boto3(self.REGIONS)
        with patch.object(handler, "boto3", fake):
            result = handler.lambda_handler({}, None)

        assert (result["written"], result["errors"]) == (6, 0)
        assert result["regions_polled"] == list(self.REGIONS)
        for region in self.REGIONS:
            assert clients[region].describe_spot_price_history.call_count == len(self.TYPES)
        # One writer, in Region then watch-list order, whatever order probes finish in.
        assert [call.kwargs["Item"]["pk"] for call in table.put_item.call_args_list] == [
            f"{itype}#{region}" for region in self.REGIONS for itype in self.TYPES
        ]

    def test_regions_are_probed_at_the_same_time(self, handler, monkeypatch):
        # Each Region's first price probe waits until every Region has reached
        # its own. Polled one after another, the first would wait alone until
        # the barrier timed out and broke.
        self._env(monkeypatch)
        fake, clients, _table = self._boto3(self.REGIONS)
        barrier = threading.Barrier(len(self.REGIONS), timeout=10)
        response = _fake_ec2().describe_spot_price_history.return_value
        for client in clients.values():
            waited = []

            def first_waits(waited=waited, **_kwargs):
                if not waited:
                    waited.append(True)
                    barrier.wait()
                return response

            client.describe_spot_price_history.side_effect = first_waits
        with patch.object(handler, "boto3", fake):
            result = handler.lambda_handler({}, None)

        assert not barrier.broken
        assert (result["written"], result["errors"]) == (6, 0)

    def test_a_region_runs_probes_per_region_types_at_a_time(self, handler, monkeypatch):
        """The first ``PROBES_PER_REGION`` probes overlap, and no more ever run at once."""
        types = tuple(f"g5.{size}" for size in ("xlarge", "2xlarge", "4xlarge", "8xlarge"))
        types += tuple(f"g6.{size}" for size in ("xlarge", "2xlarge", "4xlarge", "8xlarge"))
        self._env(monkeypatch, regions=("us-east-1",), types=types)
        # Sixteen Capacity Block calls would outrun EC2's burst of ten and be
        # paced in real time; the fakes answer at once, so lift the burst.
        monkeypatch.setattr(handler, "CAPACITY_BLOCK_BURST", 100)
        fake, clients, _table = self._boto3(("us-east-1",))
        bound = handler.PROBES_PER_REGION
        barrier = threading.Barrier(bound, timeout=10)
        lock = threading.Lock()
        state = {"active": 0, "peak": 0, "calls": 0}
        response = _fake_ec2().describe_spot_price_history.return_value

        def tracked(**_kwargs):
            with lock:
                state["calls"] += 1
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                first_wave = state["calls"] <= bound
            try:
                if first_wave:
                    barrier.wait()
                return response
            finally:
                with lock:
                    state["active"] -= 1

        clients["us-east-1"].describe_spot_price_history.side_effect = tracked
        with patch.object(handler, "boto3", fake):
            result = handler.lambda_handler({}, None)

        assert not barrier.broken
        assert state["peak"] == bound
        assert (result["written"], result["errors"]) == (len(types), 0)

    def test_a_failing_region_leaves_the_others_written(self, handler, monkeypatch):
        self._env(monkeypatch)
        fake, clients, table = self._boto3(self.REGIONS)
        broken = clients["us-west-2"]
        for operation in ("describe_spot_price_history", "describe_capacity_block_offerings"):
            getattr(broken, operation).side_effect = Exception("endpoint unreachable")
        with patch.object(handler, "boto3", fake):
            result = handler.lambda_handler({}, None)

        # Every probe of us-west-2 failed, so its pairs are errors, not zeros.
        assert (result["written"], result["errors"]) == (4, 2)
        assert {call.kwargs["Item"]["pk"] for call in table.put_item.call_args_list} == {
            f"{itype}#{region}" for itype in self.TYPES for region in ("us-east-1", "eu-west-1")
        }

    def test_regions_ask_for_capacity_blocks_at_the_same_time(self, handler, monkeypatch):
        # Each Region's first Capacity Block call waits until every Region has
        # made its own, which only passes when the Regions' passes overlap.
        self._env(monkeypatch)
        fake, clients, _table = self._boto3(self.REGIONS)
        barrier = threading.Barrier(len(self.REGIONS), timeout=10)
        response = _fake_ec2().describe_capacity_block_offerings.return_value
        for client in clients.values():
            waited = []

            def first_waits(waited=waited, **_kwargs):
                if not waited:
                    waited.append(True)
                    barrier.wait()
                return response

            client.describe_capacity_block_offerings.side_effect = first_waits
        with patch.object(handler, "boto3", fake):
            result = handler.lambda_handler({}, None)

        assert not barrier.broken
        assert (result["written"], result["errors"]) == (6, 0)
        assert result["capacity_blocks"]["calls"] == len(self.REGIONS) * len(self.TYPES) * 2

    def test_a_region_asks_for_capacity_blocks_one_call_at_a_time(self, handler, monkeypatch):
        self._env(monkeypatch, regions=("us-east-1",))
        fake, clients, _table = self._boto3(("us-east-1",))
        lock = threading.Lock()
        state = {"active": 0, "peak": 0}
        response = _fake_ec2().describe_capacity_block_offerings.return_value

        def tracked(**_kwargs):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.01)
            with lock:
                state["active"] -= 1
            return response

        clients["us-east-1"].describe_capacity_block_offerings.side_effect = tracked
        with patch.object(handler, "boto3", fake):
            handler.lambda_handler({}, None)

        assert clients["us-east-1"].describe_capacity_block_offerings.call_count == 4
        assert state["peak"] == 1

    def test_an_unexpected_probe_error_is_recorded_for_its_pair_only(self, handler, monkeypatch):
        self._env(monkeypatch, regions=("us-east-1",))
        fake, _clients, table = self._boto3(("us-east-1",))

        def probe(ec2, instance_type):
            if instance_type == "g5.xlarge":
                raise RuntimeError("probe crashed")
            return (1.0, 2)

        monkeypatch.setattr(handler, "_spot_price_summary", probe)
        with patch.object(handler, "boto3", fake):
            result = handler.lambda_handler({}, None)

        assert (result["written"], result["errors"]) == (1, 1)
        assert [call.kwargs["Item"]["pk"] for call in table.put_item.call_args_list] == [
            "g6.xlarge#us-east-1"
        ]


# ---------------------------------------------------------------------------
# Capacity Block alerts
# ---------------------------------------------------------------------------

TOPIC_ARN = "arn:aws:sns:us-east-1:123456789012:gco-global-CapacityBlockAlertTopic"
EARLIER = (NOW - timedelta(hours=1)).isoformat()


class TestOfferRecord:
    KEY = {"pk": "_capacity-block-offers#us-east-1", "sk": "capacity-block-offers"}

    def test_a_saved_record_loads_back(self, handler):
        table = MagicMock()
        handler._save_offers(table, "us-east-1", {"p5.48xlarge#24": EARLIER}, NOW, 90)
        item = table.put_item.call_args.kwargs["Item"]
        assert item == {
            **self.KEY,
            "offered": {"p5.48xlarge#24": EARLIER},
            "updated_at": NOW.isoformat(),
            "ttl": int((NOW + timedelta(days=90)).timestamp()),
        }
        # No instance_type attribute, so the by-timestamp index leaves it out.
        assert "instance_type" not in item

        table.get_item.return_value = {"Item": item}
        assert handler._load_offers(table, "us-east-1") == {"p5.48xlarge#24": EARLIER}
        assert table.get_item.call_args.kwargs == {"Key": self.KEY}

    def test_a_record_with_nothing_offered_is_not_a_baseline(self, handler):
        table = MagicMock()
        table.get_item.return_value = {"Item": {**self.KEY, "offered": {}}}
        assert handler._load_offers(table, "us-east-1") == {}

    @pytest.mark.parametrize(
        "response", [{}, {"Item": {}}, {"Item": {"offered": "p5.48xlarge#24"}}, {"Item": "x"}, "x"]
    )
    def test_no_record_or_a_malformed_one_reads_as_none(self, handler, response):
        table = MagicMock()
        table.get_item.return_value = response
        assert handler._load_offers(table, "us-east-1") is None

    def test_an_offer_time_that_is_not_a_string_is_dropped(self, handler):
        table = MagicMock()
        table.get_item.return_value = {
            "Item": {"offered": {"p5.48xlarge#24": EARLIER, "p5en.48xlarge#24": 7}}
        }
        assert handler._load_offers(table, "us-east-1") == {"p5.48xlarge#24": EARLIER}

    def test_a_read_failure_raises_for_the_caller(self, handler):
        table = MagicMock()
        table.get_item.side_effect = RuntimeError("table unreachable")
        with pytest.raises(RuntimeError, match="table unreachable"):
            handler._load_offers(table, "us-east-1")


class TestUpdateOffers:
    PAIRS = [("p5.48xlarge", 24), ("p5.48xlarge", 168), ("p5en.48xlarge", 24)]

    def test_a_pair_answered_with_instances_is_newly_offered_once(self, handler):
        offered, newly = handler._update_offers(
            {}, self.PAIRS, {("p5.48xlarge", 24): (1, 4), ("p5.48xlarge", 168): (0, 0)}, NOW
        )
        assert offered == {"p5.48xlarge#24": NOW.isoformat()}
        assert newly == [("p5.48xlarge", 24)]

        # A later run keeps the time it was first seen, and the pair is not new.
        later = NOW + timedelta(minutes=15)
        again, newly = handler._update_offers(
            offered, self.PAIRS, {("p5.48xlarge", 24): (2, 8)}, later
        )
        assert (again, newly) == (offered, [])

    def test_a_pair_answered_with_none_leaves_the_record_and_can_be_new_again(self, handler):
        offered, newly = handler._update_offers(
            {"p5.48xlarge#24": EARLIER}, self.PAIRS, {("p5.48xlarge", 24): (0, 0)}, NOW
        )
        assert (offered, newly) == ({}, [])
        _offered, newly = handler._update_offers(
            offered, self.PAIRS, {("p5.48xlarge", 24): (1, 1)}, NOW
        )
        assert newly == [("p5.48xlarge", 24)]

    def test_a_pair_ec2_did_not_answer_keeps_what_the_record_says(self, handler):
        # Refused, throttled, deferred or failed this run: unknown is not gone.
        recorded = {"p5.48xlarge#24": EARLIER, "p5en.48xlarge#24": EARLIER}
        assert handler._update_offers(recorded, self.PAIRS, {}, NOW) == (recorded, [])

    def test_offers_of_pairs_no_longer_covered_are_dropped(self, handler):
        recorded = {"p5.48xlarge#24": EARLIER, "g5.xlarge#24": EARLIER, "p5.48xlarge#1512": EARLIER}
        offered, _newly = handler._update_offers(recorded, self.PAIRS, {}, NOW)
        assert offered == {"p5.48xlarge#24": EARLIER}

    def test_new_pairs_come_in_the_order_given(self, handler):
        answers = dict.fromkeys(self.PAIRS, (1, 1))
        _offered, newly = handler._update_offers({}, list(reversed(self.PAIRS)), answers, NOW)
        assert newly == list(reversed(self.PAIRS))

    def test_the_recorded_offers_are_left_untouched(self, handler):
        recorded = {"p5.48xlarge#24": EARLIER}
        snapshot = dict(recorded)
        handler._update_offers(
            recorded,
            self.PAIRS,
            {("p5.48xlarge", 24): (0, 0), ("p5en.48xlarge", 24): (1, 1)},
            NOW,
        )
        assert recorded == snapshot


class TestAlertMessage:
    def test_one_line_per_pair_and_a_command_to_look_at_each(self, handler):
        subject, body = handler._alert_message(
            "us-east-1", [("p5.48xlarge", 24, 3, 8), ("p5en.48xlarge", 168, 1, 1)], NOW
        )
        assert subject == "GCO: Capacity Blocks offered in us-east-1 (2 new)"
        lines = body.splitlines()
        assert NOW.isoformat() in lines[0]
        assert "- p5.48xlarge, 24-hour blocks: 3 offerings, 8 instances" in lines
        assert "- p5en.48xlarge, 168-hour blocks: 1 offering, 1 instance" in lines
        assert lines[-2:] == [
            "gco capacity find-blocks -i p5.48xlarge -r us-east-1 --duration-hours 24",
            "gco capacity find-blocks -i p5en.48xlarge -r us-east-1 --duration-hours 168",
        ]

    def test_the_subject_suits_sns_in_every_region(self, handler):
        # SNS takes an ASCII subject shorter than 100 characters.
        from gco.stacks.constants import cloudformation_region_partitions

        longest = max(cloudformation_region_partitions(), key=len)
        subject, _body = handler._alert_message(longest, [("p5.48xlarge", 24, 1, 1)] * 999, NOW)
        assert subject.isascii()
        assert len(subject) < 100


def _offer_table(offered=None, *, read_error=None, write_error=None):
    """A table whose offer records hold ``offered`` (``None``: no record yet).

    Every other record reads as absent. ``read_error`` and ``write_error`` are
    raised for the offer records only.
    """
    table = MagicMock()

    def get_item(Key):
        if not Key["pk"].startswith("_capacity-block-offers#"):
            return {}
        if read_error is not None:
            raise read_error
        return {} if offered is None else {"Item": {**Key, "offered": dict(offered)}}

    def put_item(Item):
        if write_error is not None and Item["pk"].startswith("_capacity-block-offers#"):
            raise write_error

    table.get_item.side_effect = get_item
    table.put_item.side_effect = put_item
    return table


def _offer_writes(table):
    return [
        call.kwargs["Item"]
        for call in table.put_item.call_args_list
        if call.kwargs["Item"]["pk"].startswith("_capacity-block-offers#")
    ]


class TestAlertsInTheHandler:
    """With a topic configured, each Region's newly offered pairs get one message.

    ``_fake_ec2`` answers every (type, duration) pair with two offerings of
    five instances, so both of g5.xlarge's pairs (24 and 168 hours) are offered.
    """

    def _run(self, handler, monkeypatch, table, *, sns=None, ec2=None, env=None):
        _set_env(monkeypatch)
        monkeypatch.setenv("CAPACITY_BLOCK_ALERT_TOPIC_ARN", TOPIC_ARN)
        for name, value in (env or {}).items():
            monkeypatch.setenv(name, value)
        ec2 = ec2 or _fake_ec2()
        sns = sns or MagicMock()
        fake = _fake_boto3(table, ec2)
        fake.client.side_effect = lambda service, region_name=None: sns if service == "sns" else ec2
        with patch.object(handler, "boto3", fake):
            return handler.lambda_handler({}, None), sns, fake

    def test_without_a_topic_no_offer_record_is_read_or_written(self, handler, monkeypatch):
        _set_env(monkeypatch)
        table = _offer_table({})
        fake = _fake_boto3(table, _fake_ec2())
        with patch.object(handler, "boto3", fake):
            result = handler.lambda_handler({}, None)

        assert "sns" not in [call.args[0] for call in fake.client.call_args_list]
        assert [call.kwargs["Key"]["pk"] for call in table.get_item.call_args_list] == [
            "_capacity-block-refusals#us-east-1"
        ]
        assert _offer_writes(table) == []
        assert result["capacity_block_alerts"] == {
            "enabled": False,
            "alerts_published": 0,
            "pairs_newly_offered": 0,
            "regions_baselined": 0,
            "failures": 0,
        }

    def test_the_first_run_records_a_baseline_and_sends_nothing(self, handler, monkeypatch):
        table = _offer_table(None)
        result, sns, _fake = self._run(handler, monkeypatch, table)

        sns.publish.assert_not_called()
        (record,) = _offer_writes(table)
        assert set(record["offered"]) == {"g5.xlarge#24", "g5.xlarge#168"}
        assert result["capacity_block_alerts"]["regions_baselined"] == 1
        assert result["capacity_block_alerts"]["alerts_published"] == 0
        assert result["written"] == 1

    def test_newly_offered_pairs_are_announced_in_one_message(self, handler, monkeypatch, caplog):
        table = _offer_table({})
        with caplog.at_level(logging.INFO):
            result, sns, _fake = self._run(handler, monkeypatch, table)

        (call,) = sns.publish.call_args_list
        assert call.kwargs["TopicArn"] == TOPIC_ARN
        assert call.kwargs["Subject"] == "GCO: Capacity Blocks offered in us-east-1 (2 new)"
        message = call.kwargs["Message"]
        assert "- g5.xlarge, 24-hour blocks: 2 offerings, 5 instances" in message
        assert message.endswith(
            "gco capacity find-blocks -i g5.xlarge -r us-east-1 --duration-hours 168"
        )
        (record,) = _offer_writes(table)
        assert set(record["offered"]) == {"g5.xlarge#24", "g5.xlarge#168"}
        assert result["capacity_block_alerts"] == {
            "enabled": True,
            "alerts_published": 1,
            "pairs_newly_offered": 2,
            "regions_baselined": 0,
            "failures": 0,
        }
        assert "cb_alerts_published=1 cb_pairs_newly_offered=2" in caplog.text

    def test_pairs_still_offered_are_not_announced_again(self, handler, monkeypatch):
        recorded = {"g5.xlarge#24": EARLIER, "g5.xlarge#168": EARLIER}
        table = _offer_table(recorded)
        result, sns, _fake = self._run(handler, monkeypatch, table)

        sns.publish.assert_not_called()
        # The record is written every run, which keeps its expiry ahead.
        (record,) = _offer_writes(table)
        assert record["offered"] == recorded
        assert result["capacity_block_alerts"]["pairs_newly_offered"] == 0

    def test_the_alert_list_narrows_the_announced_types(self, handler, monkeypatch):
        table = _offer_table({})
        env = {
            "WATCH_INSTANCE_TYPES": "g5.xlarge,p5.48xlarge",
            "CAPACITY_BLOCK_ALERT_INSTANCE_TYPES": "p5.48xlarge",
        }
        _result, sns, _fake = self._run(handler, monkeypatch, table, env=env)

        message = sns.publish.call_args.kwargs["Message"]
        assert "p5.48xlarge" in message
        assert "g5.xlarge" not in message
        (record,) = _offer_writes(table)
        assert set(record["offered"]) == {"p5.48xlarge#24", "p5.48xlarge#168"}

    def test_a_failed_publish_is_a_warning_and_keeps_the_record(self, handler, monkeypatch, caplog):
        table = _offer_table({})
        sns = MagicMock()
        sns.publish.side_effect = client_error("AuthorizationError", operation="Publish")
        with caplog.at_level(logging.WARNING):
            result, _sns, _fake = self._run(handler, monkeypatch, table, sns=sns)

        # Not recorded as seen, so the next run announces the pairs again.
        assert _offer_writes(table) == []
        assert "could not publish the Capacity Block alert for us-east-1" in caplog.text
        assert result["capacity_block_alerts"]["failures"] == 1
        assert result["capacity_block_alerts"]["alerts_published"] == 0
        assert (result["written"], result["errors"]) == (1, 0)

    def test_a_failed_record_read_skips_the_region_for_the_run(self, handler, monkeypatch, caplog):
        table = _offer_table({}, read_error=RuntimeError("table unreachable"))
        with caplog.at_level(logging.WARNING):
            result, sns, _fake = self._run(handler, monkeypatch, table)

        sns.publish.assert_not_called()
        assert _offer_writes(table) == []
        assert "could not read the Capacity Block offers for us-east-1" in caplog.text
        assert result["capacity_block_alerts"]["failures"] == 1
        assert (result["written"], result["errors"]) == (1, 0)

    def test_a_failed_record_write_is_a_warning(self, handler, monkeypatch, caplog):
        table = _offer_table({}, write_error=RuntimeError("write refused"))
        with caplog.at_level(logging.WARNING):
            result, sns, _fake = self._run(handler, monkeypatch, table)

        sns.publish.assert_called_once()
        assert "could not record the Capacity Block offers for us-east-1" in caplog.text
        assert result["capacity_block_alerts"]["failures"] == 1
        assert result["capacity_block_alerts"]["alerts_published"] == 1
        assert (result["written"], result["errors"]) == (1, 0)

    def test_pairs_ec2_did_not_answer_are_neither_new_nor_gone(self, handler, monkeypatch):
        # Every call failed this run: the pairs are absent from the snapshot
        # and keep their place in the offer record.
        recorded = {"g5.xlarge#24": EARLIER}
        table = _offer_table(recorded)
        ec2 = _fake_ec2()
        ec2.describe_capacity_block_offerings.side_effect = RuntimeError("connection reset")
        result, sns, _fake = self._run(handler, monkeypatch, table, ec2=ec2)

        sns.publish.assert_not_called()
        (record,) = _offer_writes(table)
        assert record["offered"] == recorded
        assert result["capacity_block_alerts"]["pairs_newly_offered"] == 0

    def test_each_region_gets_a_message_of_its_own(self, handler, monkeypatch):
        table = _offer_table({})
        env = {"ENABLED_REGIONS": "us-east-1,us-west-2"}
        result, sns, _fake = self._run(handler, monkeypatch, table, env=env)

        assert [call.kwargs["Subject"] for call in sns.publish.call_args_list] == [
            "GCO: Capacity Blocks offered in us-east-1 (2 new)",
            "GCO: Capacity Blocks offered in us-west-2 (2 new)",
        ]
        assert [record["pk"] for record in _offer_writes(table)] == [
            "_capacity-block-offers#us-east-1",
            "_capacity-block-offers#us-west-2",
        ]
        assert result["capacity_block_alerts"]["alerts_published"] == 2
