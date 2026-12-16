"""Capacity-poller Lambda contracts: pooled/retried Spot Placement Scores,
spot-price and short/long Capacity Block summaries (every page read through
botocore's real paginators against a stubbed client, a failure on a later page
omitting the metric), authoritative/unknown Region enablement, omission of
failed metrics, no write when every signal fails, and preservation of
successful empty Capacity Block responses as real zeros.

Tests for lambda/capacity-poller/handler.py -- Historical Capacity Surface
poller. Drives the env parsing, the pooled/batched/multi-capacity SPS collector
with its bounded completeness retry and throttle visibility, the
region-enablement pre-check, and lambda_handler (write path, env guard,
isolation, and Regions probed in parallel on a bounded pool, each through its
own EC2 client and table resource).
"""

import json
import logging
import re
import threading
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.stub import ANY, Stubber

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

        assert handler._capacity_block_summary(client, "p5.48xlarge") == (3, 7)

    def test_a_failure_on_a_later_page_is_absent_not_partial(self, handler, stubbed_ec2):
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

        assert handler._capacity_block_summary(client, "p5.48xlarge") == (None, None)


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


class TestCapacityBlockSummary:
    def test_offering_and_instance_counts(self, handler):
        ec2 = _fake_ec2()
        offerings, total = handler._capacity_block_summary(ec2, "g5.xlarge")
        assert offerings == 2
        assert total == 5

    def test_duration_param_passed_to_api(self, handler):
        ec2 = _fake_ec2()
        handler._capacity_block_summary(ec2, "p5.48xlarge", 1512)
        kwargs = ec2.describe_capacity_block_offerings.call_args.kwargs
        assert kwargs["CapacityDurationHours"] == 1512

    def test_default_duration_is_short(self, handler):
        ec2 = _fake_ec2()
        handler._capacity_block_summary(ec2, "p5.48xlarge")
        kwargs = ec2.describe_capacity_block_offerings.call_args.kwargs
        assert kwargs["CapacityDurationHours"] == handler.DEFAULT_BLOCK_DURATION_HOURS == 24

    def test_probe_failure_is_absent_not_zero(self, handler):
        ec2 = _fake_ec2()
        ec2.describe_capacity_block_offerings.side_effect = RuntimeError("unavailable")
        assert handler._capacity_block_summary(ec2, "g5.xlarge") == (None, None)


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
        # Long-duration tier is on by default (63 days) and probed separately.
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


# ---------------------------------------------------------------------------
# Phase 3 across Regions
# ---------------------------------------------------------------------------


class TestParallelRegions:
    """Phase 3 probes up to ``REGION_WORKERS`` Regions at once, each on its own client and table."""

    REGIONS = ("us-east-1", "us-west-2", "eu-west-1")
    TYPES = ("g5.xlarge", "g6.xlarge")

    def _env(self, monkeypatch, regions=REGIONS):
        _set_env(monkeypatch)
        monkeypatch.setenv("ENABLED_REGIONS", ",".join(regions))
        monkeypatch.setenv("WATCH_INSTANCE_TYPES", ",".join(self.TYPES))

    @staticmethod
    def _boto3(regions):
        """A boto3 whose EC2 client and table resource are new for every Region, as in AWS.

        Returns the fake plus the per-Region clients and the tables in the
        order the handler created them.
        """
        default = _fake_ec2()
        default.describe_regions.side_effect = lambda **kwargs: {
            "Regions": [{"RegionName": kwargs["RegionNames"][0], "OptInStatus": "opted-in"}]
        }
        clients = {region: _fake_ec2() for region in regions}
        tables: list[MagicMock] = []

        def resource(_service):
            table = MagicMock()
            tables.append(table)
            return MagicMock(**{"Table.return_value": table})

        fake = MagicMock()
        fake.client.side_effect = lambda _service, region_name=None: clients.get(
            region_name, default
        )
        fake.resource.side_effect = resource
        return fake, clients, tables

    def test_each_region_writes_its_pairs_through_its_own_client_and_table(
        self, handler, monkeypatch
    ):
        self._env(monkeypatch)
        fake, clients, tables = self._boto3(self.REGIONS)
        with patch.object(handler, "boto3", fake):
            result = handler.lambda_handler({}, None)

        assert (result["written"], result["errors"]) == (6, 0)
        assert result["regions_polled"] == list(self.REGIONS)
        assert len(tables) == len(self.REGIONS)
        for region, table in zip(self.REGIONS, tables, strict=True):
            pks = {call.kwargs["Item"]["pk"] for call in table.put_item.call_args_list}
            assert pks == {f"{itype}#{region}" for itype in self.TYPES}
            assert clients[region].describe_spot_price_history.call_count == len(self.TYPES)

    def test_regions_are_probed_at_the_same_time(self, handler, monkeypatch):
        # Each Region's first price probe waits until every Region has reached
        # its own. Polled one after another, the first would wait alone until
        # the barrier timed out and broke.
        self._env(monkeypatch)
        fake, clients, _tables = self._boto3(self.REGIONS)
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

    def test_the_pool_never_exceeds_region_workers(self, handler, monkeypatch):
        regions = tuple(f"us-test-{index}" for index in range(1, 6))
        self._env(monkeypatch, regions)
        fake, _clients, _tables = self._boto3(regions)
        real_pool = handler.ThreadPoolExecutor
        sizes = []

        def recording_pool(max_workers):
            sizes.append(max_workers)
            return real_pool(max_workers=max_workers)

        monkeypatch.setattr(handler, "REGION_WORKERS", 2)
        monkeypatch.setattr(handler, "ThreadPoolExecutor", recording_pool)
        with patch.object(handler, "boto3", fake):
            result = handler.lambda_handler({}, None)

        assert sizes == [2]
        assert result["written"] == len(regions) * len(self.TYPES)

    def test_a_failing_region_leaves_the_others_written(self, handler, monkeypatch):
        self._env(monkeypatch)
        fake, clients, tables = self._boto3(self.REGIONS)
        broken = clients["us-west-2"]
        for operation in ("describe_spot_price_history", "describe_capacity_block_offerings"):
            getattr(broken, operation).side_effect = Exception("endpoint unreachable")
        with patch.object(handler, "boto3", fake):
            result = handler.lambda_handler({}, None)

        # Every probe of us-west-2 failed, so its pairs are errors, not zeros.
        assert (result["written"], result["errors"]) == (4, 2)
        written = {
            call.kwargs["Item"]["pk"] for table in tables for call in table.put_item.call_args_list
        }
        assert written == {
            f"{itype}#{region}" for itype in self.TYPES for region in ("us-east-1", "eu-west-1")
        }
