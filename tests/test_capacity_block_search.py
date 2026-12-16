"""
Tests for the [Capacity
Block](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-blocks.html)
search expansion — `cli/capacity/blocks.py` duration/normalization/pricing
helpers, `validate_instance_type`, date-range + pagination on
`list_capacity_block_offerings`, the consolidated `find_capacity_blocks` region
x duration sweep (de-dup, ranking, longest, the p6-b200 acceptance scenario),
multi-region `check_reservation_availability`, and the `gco capacity
find-blocks` CLI plus `find_capacity_blocks` / `reservation_check` MCP argv.

Covers:
* ``cli/capacity/blocks.py`` pure helpers — the AWS duration ladder (1-day
  increments to 14 days, then 7-day increments to 182), duration snapping and
  range resolution, hours/days coercion, ISO/date parsing, friendly instance
  normalization (p6-b200 -> p6-b200.48xlarge, p6-b300 -> p6-b300.48xlarge) and
  the UltraServer-only note for the Grace-Blackwell gb200/gb300 superchips,
  upfront-fee parsing, per-hour / per-GPU-hour pricing, and the
  offering de-dup / sort / rank / longest helpers.
* ``CapacityChecker.validate_instance_type`` — known offline spec, alias
  expansion, UltraServer-only families, EC2 InvalidInstanceType vs transient
  API error, and the live GPU-count lookup.
* ``CapacityChecker.list_capacity_block_offerings`` — StartDateRange/EndDateRange
  wiring, NextToken pagination, pricing enrichment, and graceful handling of the
  unsupported-region (ClientError / BotoCoreError) paths.
* ``CapacityChecker.find_capacity_blocks`` — the region x duration sweep, probe
  de-duplication, ranking, longest-block selection, invalid/UltraServer short
  circuits, and the end-to-end acceptance scenario (1x p6-b200.48xlarge across
  four regions for 1-63 days).
* ``CapacityChecker.check_reservation_availability`` — the new explicit regions
  list, parallel fan-out, date window, and day-based duration.
* The ``gco capacity find-blocks`` CLI command and the enhanced
  ``reservation-check`` options, plus the ``find_capacity_blocks`` /
  ``reservation_check`` MCP argv translation.
"""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import BotoCoreError, ClientError
from click.testing import CliRunner

from cli.capacity import blocks
from cli.config import GCOConfig
from tests._cli_results import error_messages


def _make_checker():
    from cli.capacity import CapacityChecker

    with patch("cli.capacity.checker.get_config") as mock_config:
        mock_config.return_value = MagicMock(spec=GCOConfig, default_region="us-east-1")
        return CapacityChecker()


# =============================================================================
# blocks.py — duration math
# =============================================================================


class TestDurationLadder:
    def test_days_ladder_shape(self):
        days = blocks.capacity_block_duration_days()
        assert days[0] == 1
        assert 14 in days
        assert 21 in days  # first weekly step after the daily range
        assert days[-1] == 182
        # 1..14 contiguous, then 7-day steps.
        assert list(days[:14]) == list(range(1, 15))
        assert all((d - 14) % 7 == 0 for d in days[14:])

    def test_hours_ladder_mirrors_days(self):
        hours = blocks.capacity_block_duration_hours()
        assert hours[0] == 24
        assert hours[-1] == 182 * 24
        assert 63 * 24 in hours  # 63 days = 9 weeks is valid

    def test_is_valid_duration_hours(self):
        assert blocks.is_valid_duration_hours(24)
        assert blocks.is_valid_duration_hours(63 * 24)
        assert not blocks.is_valid_duration_hours(30)
        assert not blocks.is_valid_duration_hours(0)

    def test_snap_below_range_clamps_to_min(self):
        assert blocks.snap_duration_hours(1) == 24

    def test_snap_above_range_clamps_to_max(self):
        assert blocks.snap_duration_hours(10_000) == 182 * 24

    def test_snap_nearest_ties_round_up(self):
        # 36h is exactly between 24h and 48h -> rounds up to 48.
        assert blocks.snap_duration_hours(36) == 48

    def test_snap_picks_closest_valid(self):
        assert blocks.snap_duration_hours(50) == 48
        assert blocks.snap_duration_hours(70) == 72

    def test_coerce_hours_prefers_days(self):
        assert blocks.coerce_hours(24, 3) == 72
        assert blocks.coerce_hours(48, None) == 48
        assert blocks.coerce_hours(None, None) is None

    def test_hours_to_days(self):
        assert blocks.hours_to_days(48) == 2.0
        assert blocks.hours_to_days(36) == 1.5
        assert blocks.hours_to_days(None) is None


class TestResolveSearchDurations:
    def test_default_is_24h(self):
        assert blocks.resolve_search_durations() == [24]

    def test_single_duration_snaps(self):
        assert blocks.resolve_search_durations(duration_hours=50) == [48]

    def test_range_expands_to_valid_values(self):
        result = blocks.resolve_search_durations(min_duration_hours=24, max_duration_hours=72)
        assert result == [24, 48, 72]

    def test_open_ended_min_only(self):
        result = blocks.resolve_search_durations(min_duration_hours=180 * 24)
        assert result == [182 * 24]

    def test_open_ended_max_only(self):
        result = blocks.resolve_search_durations(max_duration_hours=48)
        assert result == [24, 48]

    def test_inverted_range_is_normalized(self):
        result = blocks.resolve_search_durations(min_duration_hours=72, max_duration_hours=24)
        assert result == [24, 48, 72]

    def test_tight_range_with_no_valid_value_snaps(self):
        # 30h..40h straddles no valid duration; falls back to a single snap.
        result = blocks.resolve_search_durations(min_duration_hours=30, max_duration_hours=40)
        assert len(result) == 1
        assert blocks.is_valid_duration_hours(result[0])

    def test_find_longest_sweeps_full_ladder(self):
        result = blocks.resolve_search_durations(find_longest=True)
        assert result == list(blocks.capacity_block_duration_hours())

    def test_find_longest_respects_range(self):
        result = blocks.resolve_search_durations(
            find_longest=True, min_duration_hours=24, max_duration_hours=72
        )
        assert result == [24, 48, 72]

    def test_acceptance_window_1_to_63_days(self):
        result = blocks.resolve_search_durations(min_duration_hours=24, max_duration_hours=63 * 24)
        # 1..14 days plus 21,28,...,63 days.
        assert result[0] == 24
        assert result[-1] == 63 * 24
        assert 14 * 24 in result
        assert 63 * 24 in result


# =============================================================================
# blocks.py — date parsing
# =============================================================================


class TestParseDateInput:
    def test_none_passthrough(self):
        assert blocks.parse_date_input(None) is None

    def test_empty_string(self):
        assert blocks.parse_date_input("   ") is None

    def test_date_only(self):
        dt = blocks.parse_date_input("2026-07-01")
        assert dt == datetime(2026, 7, 1, tzinfo=UTC)

    def test_iso_with_z(self):
        dt = blocks.parse_date_input("2026-07-01T11:30:00Z")
        assert dt == datetime(2026, 7, 1, 11, 30, tzinfo=UTC)

    def test_naive_datetime_gets_utc(self):
        # Deliberately naive: the branch under test is "assume UTC when absent".
        dt = blocks.parse_date_input(datetime(2026, 7, 1, 9, 0))  # noqa: DTZ001
        assert dt.tzinfo is UTC

    def test_aware_datetime_passthrough(self):
        src = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)
        assert blocks.parse_date_input(src) is src

    def test_bad_value_raises(self):
        with pytest.raises(ValueError, match="Invalid date"):
            blocks.parse_date_input("not-a-date")

    @pytest.mark.parametrize("text", ["2026-07-10", " 2026-07-10 ", "20260710"])
    def test_through_end_of_day_widens_a_date(self, text):
        assert blocks.parse_date_input(text, through_end_of_day=True) == datetime(
            2026, 7, 10, 23, 59, 59, tzinfo=UTC
        )

    @pytest.mark.parametrize(
        "value",
        ["2026-07-10T09:00:00Z", "2026-07-10T00:00:00", datetime(2026, 7, 10, tzinfo=UTC)],
    )
    def test_through_end_of_day_leaves_timestamps_alone(self, value):
        parsed = blocks.parse_date_input(value, through_end_of_day=True)
        assert parsed == blocks.parse_date_input(value)

    def test_through_end_of_day_none_and_blank(self):
        assert blocks.parse_date_input(None, through_end_of_day=True) is None
        assert blocks.parse_date_input("", through_end_of_day=True) is None


class TestGroupRejections:
    def test_groups_by_code_and_message_ignoring_the_time_of_day(self):
        # EC2 stamps the request time into the end-date message, so a sweep
        # refused for one reason comes back with 21 slightly different
        # strings; they are one group, labelled by the first message seen.
        rejected = [
            {
                "region": "us-east-1",
                "duration_hours": 24,
                "error_code": "InvalidParameterValue",
                "error": "End date must not be later than Sun Nov 08 17:07:06 UTC 2026.",
            },
            {
                "region": "us-east-1",
                "duration_hours": 48,
                "error_code": "InvalidParameterValue",
                "error": "End date must not be later than Sun Nov 08 17:08:16 UTC 2026.",
            },
            {
                "region": "us-west-2",
                "duration_hours": 63 * 24,
                "error_code": "InvalidParameterValue",
                "error": "The duration is not valid.",
            },
        ]
        assert blocks.group_rejections(rejected) == [
            {
                "error_code": "InvalidParameterValue",
                "error": "End date must not be later than Sun Nov 08 17:07:06 UTC 2026.",
                "probes": ["us-east-1 1d", "us-east-1 2d"],
            },
            {
                "error_code": "InvalidParameterValue",
                "error": "The duration is not valid.",
                "probes": ["us-west-2 63d"],
            },
        ]

    def test_missing_fields_do_not_break_grouping(self):
        assert blocks.group_rejections([{"region": "us-east-1"}]) == [
            {"error_code": "", "error": "", "probes": ["us-east-1 0d"]}
        ]

    def test_empty(self):
        assert blocks.group_rejections([]) == []


# =============================================================================
# blocks.py — instance normalization
# =============================================================================


class TestNormalizeInstanceType:
    def test_canonical_unchanged(self):
        assert blocks.normalize_instance_type("p5.48xlarge") == ("p5.48xlarge", None)

    def test_alias_expands(self):
        canonical, note = blocks.normalize_instance_type("p6-b200")
        assert canonical == "p6-b200.48xlarge"
        assert note and "p6-b200.48xlarge" in note

    def test_alias_case_insensitive(self):
        canonical, _ = blocks.normalize_instance_type("P6-B200")
        assert canonical == "p6-b200.48xlarge"

    def test_b300_alias_expands_to_standalone(self):
        # B300 is a standalone EC2 type (p6-b300.48xlarge), like B200 — not
        # UltraServer-only.
        canonical, note = blocks.normalize_instance_type("p6-b300")
        assert canonical == "p6-b300.48xlarge"
        assert note and "p6-b300.48xlarge" in note

    def test_ultraserver_only_gb300(self):
        # The Grace-Blackwell GB300 superchip ships only as P6e-GB300 UltraServers.
        canonical, note = blocks.normalize_instance_type("gb300")
        assert canonical == "gb300"
        assert note and "UltraServer" in note

    def test_ultraserver_only_p6e_gb300(self):
        canonical, note = blocks.normalize_instance_type("p6e-gb300")
        assert canonical == "p6e-gb300"
        assert note and "UltraServer" in note

    @pytest.mark.parametrize(
        ("alias", "canonical"),
        [
            ("p7-rubin", "p7-rubin.48xlarge"),
            ("rubin", "p7-rubin.48xlarge"),
            ("trn3", "trn3.48xlarge"),
        ],
    )
    def test_the_december_2026_types_have_aliases(self, alias, canonical):
        assert blocks.normalize_instance_type(alias)[0] == canonical

    @pytest.mark.parametrize(
        ("family", "ultraserver"),
        [
            ("p7-verarubin", "u-p7-verarubinx72"),
            ("p7n-verarubin", "u-p7n-verarubinx72"),
            ("verarubin", "p7-rubin.48xlarge"),
        ],
    )
    def test_vera_rubin_is_ultraserver_only(self, family, ultraserver):
        # Vera Rubin NVL72 ships only as UltraServers; the note names the
        # UltraServer type to search, or the standalone Rubin type.
        canonical, note = blocks.normalize_instance_type(family)
        assert canonical == family
        assert note and ultraserver in note

    def test_unknown_passthrough(self):
        assert blocks.normalize_instance_type("zz9.fake") == ("zz9.fake", None)


# =============================================================================
# blocks.py — pricing
# =============================================================================


class TestPricing:
    def test_parse_upfront_fee_string(self):
        assert blocks.parse_upfront_fee("4500.00") == 4500.0

    def test_parse_upfront_fee_number(self):
        assert blocks.parse_upfront_fee(4500) == 4500.0

    def test_parse_upfront_fee_bad(self):
        assert blocks.parse_upfront_fee("free") is None
        assert blocks.parse_upfront_fee(None) is None
        assert blocks.parse_upfront_fee(True) is None

    def test_compute_pricing_full(self):
        result = blocks.compute_offering_pricing("4800.00", 24, 1, 8)
        assert result["upfront_fee_usd"] == 4800.0
        assert result["price_per_hour"] == 200.0
        assert result["price_per_instance_hour"] == 200.0
        assert result["price_per_gpu_hour"] == 25.0

    def test_compute_pricing_multi_instance(self):
        result = blocks.compute_offering_pricing("9600.00", 24, 2, 8)
        assert result["price_per_hour"] == 400.0  # whole block (2 instances) / hour
        assert result["price_per_instance_hour"] == 200.0
        assert result["price_per_gpu_hour"] == 25.0

    def test_compute_pricing_no_gpu_count(self):
        result = blocks.compute_offering_pricing("4800.00", 24, 1, None)
        assert result["price_per_instance_hour"] == 200.0
        assert result["price_per_gpu_hour"] is None

    def test_compute_pricing_missing_fee(self):
        result = blocks.compute_offering_pricing(None, 24, 1, 8)
        assert result["upfront_fee_usd"] is None
        assert result["price_per_hour"] is None

    def test_compute_pricing_zero_duration(self):
        result = blocks.compute_offering_pricing("100", 0, 1, 8)
        assert result["price_per_hour"] is None


# =============================================================================
# blocks.py — dedupe / sort / rank
# =============================================================================


def _off(region, az, oid, dur_h=24, start="2026-07-01T11:30:00", gpu_hr=None, fee=1000.0):
    return {
        "type": "capacity_block",
        "offering_id": oid,
        "instance_type": "p5.48xlarge",
        "availability_zone": az,
        "region": region,
        "instance_count": 1,
        "duration_hours": dur_h,
        "duration_days": round(dur_h / 24, 2),
        "start_date": start,
        "upfront_fee": str(fee),
        "upfront_fee_usd": fee,
        "price_per_hour": round(fee / dur_h, 4),
        "price_per_instance_hour": round(fee / dur_h, 4),
        "price_per_gpu_hour": gpu_hr,
        "gpus_per_instance": 8,
    }


class TestDedupeSortRank:
    def test_offering_identity_prefers_id(self):
        assert blocks.offering_identity({"offering_id": "cbo-1"}) == ("id", "cbo-1")

    def test_offering_identity_fallback_tuple(self):
        ident = blocks.offering_identity(
            {
                "region": "us-east-1",
                "availability_zone": "a",
                "start_date": "x",
                "duration_hours": 24,
            }
        )
        assert ident[0] == "tuple"

    def test_dedupe_by_offering_id(self):
        offerings = [_off("us-east-1", "a", "cbo-1"), _off("us-east-1", "a", "cbo-1")]
        assert len(blocks.dedupe_offerings(offerings)) == 1

    def test_dedupe_keeps_distinct(self):
        offerings = [_off("us-east-1", "a", "cbo-1"), _off("us-east-1", "a", "cbo-2")]
        assert len(blocks.dedupe_offerings(offerings)) == 2

    def test_sort_by_region_az_start(self):
        offerings = [
            _off("us-west-2", "us-west-2a", "cbo-3"),
            _off("us-east-1", "us-east-1b", "cbo-2"),
            _off("us-east-1", "us-east-1a", "cbo-1"),
        ]
        ordered = blocks.sort_offerings(offerings)
        assert [o["offering_id"] for o in ordered] == ["cbo-1", "cbo-2", "cbo-3"]

    def test_rank_cheapest_gpu_hour_first(self):
        offerings = [
            _off("us-east-1", "a", "cbo-expensive", gpu_hr=30.0),
            _off("us-east-1", "a", "cbo-cheap", gpu_hr=10.0),
            _off("us-east-1", "a", "cbo-none", gpu_hr=None),
        ]
        ranked = blocks.rank_offerings(offerings)
        assert ranked[0]["offering_id"] == "cbo-cheap"
        assert ranked[-1]["offering_id"] == "cbo-none"  # missing price sorts last

    def test_longest_offering(self):
        offerings = [
            _off("us-east-1", "a", "cbo-short", dur_h=24),
            _off("us-east-1", "a", "cbo-long", dur_h=63 * 24),
        ]
        longest = blocks.longest_offering(offerings)
        assert longest["offering_id"] == "cbo-long"

    def test_longest_offering_empty(self):
        assert blocks.longest_offering([]) is None


# =============================================================================
# CapacityChecker.validate_instance_type
# =============================================================================


class TestValidateInstanceType:
    @staticmethod
    def _checker_describing_8_gpus():
        """A checker whose EC2 client reports an 8-GPU type.

        These cases used to need no mock because a checked-in offline catalog
        answered them without touching AWS. That catalog is gone, so the EC2 call
        must be stubbed — otherwise the test passes only on a machine that
        happens to have credentials and silently makes a live API call in CI.
        """
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_instance_types.return_value = {
            "InstanceTypes": [
                {
                    "GpuInfo": {
                        "Gpus": [{"Count": 8, "Name": "H100", "Manufacturer": "NVIDIA"}],
                    }
                }
            ]
        }
        checker._session.client = MagicMock(return_value=mock_ec2)
        return checker

    def test_confirmed_type_is_valid_and_known(self):
        checker = self._checker_describing_8_gpus()
        result = checker.validate_instance_type("p5.48xlarge")
        assert result["valid"] is True
        assert result["known"] is True
        assert result["gpu_count"] == 8
        assert result["instance_type"] == "p5.48xlarge"

    def test_alias_expands_and_is_known(self):
        checker = self._checker_describing_8_gpus()
        result = checker.validate_instance_type("p6-b200")
        assert result["instance_type"] == "p6-b200.48xlarge"
        assert result["valid"] is True
        assert result["known"] is True
        assert result["gpu_count"] == 8
        assert "p6-b200.48xlarge" in result["note"]
        # The canonical name is what reaches EC2, not the friendly alias.
        checker._session.client.return_value.describe_instance_types.assert_called_once_with(
            InstanceTypes=["p6-b200.48xlarge"]
        )

    def test_b300_is_valid_standalone(self):
        checker = self._checker_describing_8_gpus()
        result = checker.validate_instance_type("p6-b300")
        assert result["instance_type"] == "p6-b300.48xlarge"
        assert result["valid"] is True
        assert result["known"] is True
        assert result["gpu_count"] == 8

    def test_ultraserver_only_is_invalid(self):
        checker = _make_checker()
        result = checker.validate_instance_type("gb300")
        assert result["valid"] is False
        assert "UltraServer" in result["note"]

    def test_invalid_type_via_ec2(self):
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_instance_types.side_effect = ClientError(
            {"Error": {"Code": "InvalidInstanceType", "Message": "bad"}},
            "DescribeInstanceTypes",
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        result = checker.validate_instance_type("zz9.fake")
        assert result["valid"] is False

    def test_ec2_confirmation_marks_the_type_known(self):
        """``known`` now means "EC2 described it", not "it is in our catalog".

        The hardcoded GPU catalog that used to define ``known`` was removed, so
        the flag reflects live confirmation. It is reported for information only
        and gates nothing.
        """
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_instance_types.return_value = {
            "InstanceTypes": [{"GpuInfo": {"Gpus": [{"Count": 4}]}}]
        }
        checker._session.client = MagicMock(return_value=mock_ec2)
        result = checker.validate_instance_type("g6.48xlarge")
        assert result["valid"] is True
        assert result["known"] is True
        assert result["gpu_count"] == 4

    def test_trn3s_trainium3_devices_are_not_gpus(self):
        """trn3 lists 16 Trainium3 devices under GpuInfo, made by Annapurna."""
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_instance_types.return_value = {
            "InstanceTypes": [
                {
                    "GpuInfo": {
                        "Gpus": [{"Count": 16, "Name": "Trainium3", "Manufacturer": "Annapurna"}]
                    }
                }
            ]
        }
        checker._session.client = MagicMock(return_value=mock_ec2)
        result = checker.validate_instance_type("trn3.48xlarge")
        assert (result["known"], result["gpu_count"]) == (True, 0)

    def test_gpu_count_sums_across_accelerator_models(self):
        """A heterogeneous Gpus[] list must not be read as Gpus[0]."""
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_instance_types.return_value = {
            "InstanceTypes": [{"GpuInfo": {"Gpus": [{"Count": 4}, {"Count": 2}]}}]
        }
        checker._session.client = MagicMock(return_value=mock_ec2)
        assert checker.validate_instance_type("g6.48xlarge")["gpu_count"] == 6

    def test_empty_instance_types_is_valid_but_not_offered_here(self):
        """An empty result means "not offered in this region", not "bogus type".

        EC2 raises InvalidInstanceType for a type that does not exist; it returns
        an empty list for a real type the consulted region does not offer.
        Collapsing the two would reject a p5 in a region that merely lacks it —
        which the removed hardcoded catalog used to paper over by short-circuiting
        the lookup entirely.
        """
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_instance_types.return_value = {"InstanceTypes": []}
        checker._session.client = MagicMock(return_value=mock_ec2)
        result = checker.validate_instance_type("p5.48xlarge")
        assert result["valid"] is True
        assert result["known"] is False
        assert "not offered" in (result["note"] or "")

    def test_transient_api_error_leaves_unverified(self):
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_instance_types.side_effect = ClientError(
            {"Error": {"Code": "Throttling", "Message": "slow"}}, "DescribeInstanceTypes"
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        result = checker.validate_instance_type("g6.unknown")
        assert result["valid"] is True
        assert "Could not verify" in result["note"]

    def test_generic_exception_leaves_unverified(self):
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_instance_types.side_effect = RuntimeError("boom")
        checker._session.client = MagicMock(return_value=mock_ec2)
        result = checker.validate_instance_type("g6.unknown")
        assert result["valid"] is True
        assert "Could not verify" in result["note"]


# =============================================================================
# CapacityChecker.list_capacity_block_offerings — date range + pagination
# =============================================================================


class TestListCapacityBlockOfferingsEnhanced:
    def _ec2_with(self, *responses):
        mock_ec2 = MagicMock()
        mock_ec2.describe_capacity_block_offerings.side_effect = list(responses)
        return mock_ec2

    def test_date_range_threaded_to_api(self):
        # EndDateRange bounds an offering's *end*, so "latest start" is sent as
        # latest_start + duration: a 7-day block may start as late as July 10
        # only if the range reaches July 17. Sending July 10 itself excluded
        # every block starting after July 3 and, for any window shorter than
        # the duration, made EC2 reject the request ("The duration is not valid").
        checker = _make_checker()
        mock_ec2 = self._ec2_with({"CapacityBlockOfferings": []})
        checker._session.client = MagicMock(return_value=mock_ec2)
        checker.list_capacity_block_offerings(
            "us-east-1",
            "p5.48xlarge",
            duration_hours=168,
            earliest_start=datetime(2026, 7, 1, tzinfo=UTC),
            latest_start=datetime(2026, 7, 10, tzinfo=UTC),
        )
        kwargs = mock_ec2.describe_capacity_block_offerings.call_args[1]
        assert kwargs["StartDateRange"] == datetime(2026, 7, 1, tzinfo=UTC)
        assert kwargs["EndDateRange"] == datetime(2026, 7, 17, tzinfo=UTC)

    def test_no_dates_sends_no_range(self):
        checker = _make_checker()
        mock_ec2 = self._ec2_with({"CapacityBlockOfferings": []})
        checker._session.client = MagicMock(return_value=mock_ec2)
        checker.list_capacity_block_offerings("us-east-1", "p5.48xlarge")
        kwargs = mock_ec2.describe_capacity_block_offerings.call_args[1]
        assert "StartDateRange" not in kwargs
        assert "EndDateRange" not in kwargs

    def test_unsupported_type_invalidparametervalue_returns_empty(self):
        # EC2 reports "no Capacity Blocks for this type here" as
        # InvalidParameterValue too (eu-west-3 answers this for p5.48xlarge);
        # the phrase marks it as the expected, quiet case.
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_capacity_block_offerings.side_effect = ClientError(
            {
                "Error": {
                    "Code": "InvalidParameterValue",
                    "Message": (
                        "The instance type 'p5.48xlarge' is not supported for Capacity "
                        "Blocks in 'eu-west-3'. Specify a compatible instance type and try again."
                    ),
                }
            },
            "DescribeCapacityBlockOfferings",
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        assert checker.list_capacity_block_offerings("eu-west-3", "p5.48xlarge") == []

    @pytest.mark.parametrize(
        ("code", "message"),
        [
            (
                "InvalidParameterValue",
                "The duration is not valid. Specify a new duration and try again.",
            ),
            (
                "InvalidParameterValue",
                "The instance count is not valid. Refer to the Capacity Blocks user guide.",
            ),
            (
                "InvalidParameterValue",
                "The end date is not valid. End date must not be later than Sun Nov 08.",
            ),
            ("InvalidParameterCombination", "Specify either InstanceType or UltraserverType."),
        ],
    )
    def test_rejected_request_raises_instead_of_empty(self, code, message):
        # Every other InvalidParameterValue / InvalidParameterCombination is EC2
        # refusing the request. It used to be swallowed as "no offerings" and
        # the caller was then told to try a wider window.
        from cli.capacity import CapacityBlockRequestError, CapacityCheckError

        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_capacity_block_offerings.side_effect = ClientError(
            {"Error": {"Code": code, "Message": message}}, "DescribeCapacityBlockOfferings"
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        with pytest.raises(CapacityBlockRequestError) as excinfo:
            checker.list_capacity_block_offerings("us-east-1", "p5.48xlarge", duration_hours=48)
        error = excinfo.value
        assert isinstance(error, CapacityCheckError)
        assert (error.region, error.duration_hours) == ("us-east-1", 48)
        assert error.error_code == code
        assert error.message == message
        assert (
            str(error) == f"EC2 rejected the Capacity Block search in us-east-1 ({code}): {message}"
        )

    def test_rejected_request_without_message_uses_the_error_text(self):
        from cli.capacity import CapacityBlockRequestError

        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_capacity_block_offerings.side_effect = ClientError(
            {"Error": {"Code": "InvalidParameterValue"}}, "DescribeCapacityBlockOfferings"
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        with pytest.raises(CapacityBlockRequestError) as excinfo:
            checker.list_capacity_block_offerings("us-east-1", "p5.48xlarge")
        assert "InvalidParameterValue" in excinfo.value.message

    def test_pagination_follows_next_token(self):
        checker = _make_checker()
        page1 = {
            "CapacityBlockOfferings": [
                {
                    "CapacityBlockOfferingId": "cbo-1",
                    "InstanceType": "p5.48xlarge",
                    "AvailabilityZone": "us-east-1a",
                    "InstanceCount": 1,
                    "CapacityBlockDurationHours": 24,
                    "StartDate": datetime(2026, 7, 1, 11, 30, tzinfo=UTC),
                    "UpfrontFee": "4800.00",
                }
            ],
            "NextToken": "page2",
        }
        page2 = {
            "CapacityBlockOfferings": [
                {
                    "CapacityBlockOfferingId": "cbo-2",
                    "InstanceType": "p5.48xlarge",
                    "AvailabilityZone": "us-east-1b",
                    "InstanceCount": 1,
                    "CapacityBlockDurationHours": 24,
                    "StartDate": datetime(2026, 7, 2, 11, 30, tzinfo=UTC),
                    "UpfrontFee": "4900.00",
                }
            ]
        }
        mock_ec2 = self._ec2_with(page1, page2)
        checker._session.client = MagicMock(return_value=mock_ec2)
        offerings = checker.list_capacity_block_offerings("us-east-1", "p5.48xlarge")
        assert len(offerings) == 2
        assert mock_ec2.describe_capacity_block_offerings.call_count == 2
        # Second call carried the NextToken.
        second_kwargs = mock_ec2.describe_capacity_block_offerings.call_args_list[1][1]
        assert second_kwargs["NextToken"] == "page2"

    def test_pricing_enrichment(self):
        checker = _make_checker()
        mock_ec2 = self._ec2_with(
            {
                "CapacityBlockOfferings": [
                    {
                        "CapacityBlockOfferingId": "cbo-1",
                        "InstanceType": "p5.48xlarge",
                        "AvailabilityZone": "us-east-1a",
                        "InstanceCount": 1,
                        "CapacityBlockDurationHours": 24,
                        "StartDate": datetime(2026, 7, 1, 11, 30, tzinfo=UTC),
                        "UpfrontFee": "4800.00",
                    }
                ]
            }
        )
        # GPUs per instance is resolved live now that the offline catalog is gone,
        # so the same mock client answers DescribeInstanceTypes too.
        mock_ec2.describe_instance_types.return_value = {
            "InstanceTypes": [
                {
                    "InstanceType": "p5.48xlarge",
                    "VCpuInfo": {"DefaultVCpus": 192},
                    "MemoryInfo": {"SizeInMiB": 2097152},
                    "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
                    "GpuInfo": {
                        "Gpus": [
                            {
                                "Name": "H100",
                                "Manufacturer": "NVIDIA",
                                "Count": 8,
                                "MemoryInfo": {"SizeInMiB": 81920},
                            }
                        ],
                        "TotalGpuMemoryInMiB": 655360,
                    },
                }
            ]
        }
        checker._session.client = MagicMock(return_value=mock_ec2)
        offerings = checker.list_capacity_block_offerings("us-east-1", "p5.48xlarge")
        o = offerings[0]
        # p5.48xlarge = 8 GPUs, per the live description above.
        assert o["upfront_fee"] == "4800.00"  # raw preserved
        assert o["upfront_fee_usd"] == 4800.0
        assert o["price_per_hour"] == 200.0
        assert o["price_per_gpu_hour"] == 25.0
        assert o["duration_days"] == 1.0
        assert o["gpus_per_instance"] == 8

    def test_duration_minutes_fallback(self):
        checker = _make_checker()
        mock_ec2 = self._ec2_with(
            {
                "CapacityBlockOfferings": [
                    {
                        "CapacityBlockOfferingId": "cbo-1",
                        "InstanceType": "p5.48xlarge",
                        "AvailabilityZone": "us-east-1a",
                        "InstanceCount": 1,
                        "CapacityBlockDurationMinutes": 1440,
                        "StartDate": datetime(2026, 7, 1, 11, 30, tzinfo=UTC),
                        "UpfrontFee": "4800.00",
                    }
                ]
            }
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        offerings = checker.list_capacity_block_offerings("us-east-1", "p5.48xlarge")
        assert offerings[0]["duration_hours"] == 24

    def test_explicit_gpus_per_instance_used(self):
        checker = _make_checker()
        mock_ec2 = self._ec2_with(
            {
                "CapacityBlockOfferings": [
                    {
                        "CapacityBlockOfferingId": "cbo-1",
                        "InstanceType": "unknown.type",
                        "AvailabilityZone": "us-east-1a",
                        "InstanceCount": 1,
                        "CapacityBlockDurationHours": 24,
                        "StartDate": datetime(2026, 7, 1, 11, 30, tzinfo=UTC),
                        "UpfrontFee": "2400.00",
                    }
                ]
            }
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        offerings = checker.list_capacity_block_offerings(
            "us-east-1", "unknown.type", gpus_per_instance=4
        )
        assert offerings[0]["price_per_gpu_hour"] == 25.0

    def test_unsupported_region_clienterror_returns_empty(self):
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_capacity_block_offerings.side_effect = ClientError(
            {"Error": {"Code": "Unsupported", "Message": "no"}},
            "DescribeCapacityBlockOfferings",
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        assert checker.list_capacity_block_offerings("ap-south-1", "p5.48xlarge") == []

    def test_unsupported_region_invalidaction_returns_empty(self):
        # eu-west-1 returns InvalidAction (the Capacity Block API isn't available
        # there); treated as an expected unsupported-region signal, so it returns
        # [] quietly rather than raising or logging a warning.
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_capacity_block_offerings.side_effect = ClientError(
            {"Error": {"Code": "InvalidAction", "Message": "not valid for this web service"}},
            "DescribeCapacityBlockOfferings",
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        assert checker.list_capacity_block_offerings("eu-west-1", "p5.48xlarge") == []

    def test_adaptive_retry_config_applied(self):
        # The capacity-block client uses adaptive retries so the parallel sweep
        # degrades gracefully under RequestLimitExceeded instead of failing fast.
        checker = _make_checker()
        mock_ec2 = self._ec2_with({"CapacityBlockOfferings": []})
        checker._session.client = MagicMock(return_value=mock_ec2)
        checker.list_capacity_block_offerings("us-east-1", "p5.48xlarge")
        # Resolving GPUs per instance opens its own plain client, so pick the
        # capacity-block call by the kwarg under test rather than trusting the
        # call order.
        cfg = next(
            call.kwargs["config"]
            for call in checker._session.client.call_args_list
            if "config" in call.kwargs
        )
        assert cfg.retries["mode"] == "adaptive"
        assert cfg.retries["max_attempts"] == 10

    def test_botocore_error_is_a_failed_lookup_not_no_offerings(self):
        # A failed connection searched nothing; it used to read as "no offerings".
        from cli.capacity import CapacityBlockLookupError

        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_capacity_block_offerings.side_effect = BotoCoreError()
        checker._session.client = MagicMock(return_value=mock_ec2)
        with pytest.raises(CapacityBlockLookupError) as excinfo:
            checker.list_capacity_block_offerings("cn-north-1", "p5.48xlarge")
        assert excinfo.value.as_probe() == {
            "region": "cn-north-1",
            "duration_hours": 24,
            "error_code": "BotoCoreError",
            "error": str(BotoCoreError()),
        }

    @pytest.mark.parametrize(
        ("code", "message"),
        [
            ("InternalError", "boom"),
            ("UnauthorizedOperation", "You are not authorized to perform this operation."),
            ("RequestLimitExceeded", "Request limit exceeded."),
        ],
    )
    def test_other_clienterror_is_a_failed_lookup_naming_ec2s_reason(self, code, message):
        from cli.capacity import CapacityBlockLookupError, CapacityBlockSearchError

        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_capacity_block_offerings.side_effect = ClientError(
            {"Error": {"Code": code, "Message": message}},
            "DescribeCapacityBlockOfferings",
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        with pytest.raises(CapacityBlockLookupError) as excinfo:
            checker.list_capacity_block_offerings("us-east-1", "p5.48xlarge", duration_hours=48)
        assert isinstance(excinfo.value, CapacityBlockSearchError)
        assert str(excinfo.value) == (
            f"The Capacity Block search in us-east-1 failed ({code}): {message}"
        )
        assert excinfo.value.as_probe()["duration_hours"] == 48

    def test_clienterror_without_a_code_or_message_keeps_the_error_text(self):
        from cli.capacity import CapacityBlockLookupError

        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_capacity_block_offerings.side_effect = ClientError(
            {"Error": {}}, "DescribeCapacityBlockOfferings"
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        with pytest.raises(CapacityBlockLookupError) as excinfo:
            checker.list_capacity_block_offerings("us-east-1", "p5.48xlarge")
        assert excinfo.value.error_code == "ClientError"
        assert "DescribeCapacityBlockOfferings" in excinfo.value.message


# =============================================================================
# CapacityChecker.find_capacity_blocks
# =============================================================================


def _enriched(region, az, oid, dur_h, start, fee_usd, gpu_hr, count=1):
    return {
        "type": "capacity_block",
        "offering_id": oid,
        "instance_type": "p6-b200.48xlarge",
        "availability_zone": az,
        "region": region,
        "instance_count": count,
        "duration_hours": dur_h,
        "duration_days": round(dur_h / 24, 2),
        "start_date": start,
        "end_date": None,
        "upfront_fee": str(fee_usd),
        "upfront_fee_usd": float(fee_usd),
        "price_per_hour": round(fee_usd / dur_h, 4),
        "price_per_instance_hour": round(fee_usd / dur_h / count, 4),
        "price_per_gpu_hour": gpu_hr,
        "gpus_per_instance": 8,
        "currency": "USD",
        "tenancy": "default",
    }


class TestFindCapacityBlocks:
    def test_invalid_instance_type_short_circuits(self):
        checker = _make_checker()
        mock_ec2 = MagicMock()
        mock_ec2.describe_instance_types.side_effect = ClientError(
            {"Error": {"Code": "InvalidInstanceType", "Message": "bad"}},
            "DescribeInstanceTypes",
        )
        checker._session.client = MagicMock(return_value=mock_ec2)
        with patch.object(checker, "list_capacity_block_offerings") as mock_list:
            report = checker.find_capacity_blocks("zz9.fake", regions=["us-east-1"])
        assert report["valid_instance_type"] is False
        assert report["offerings_found"] == 0
        mock_list.assert_not_called()

    def test_ultraserver_only_short_circuits_with_note(self):
        checker = _make_checker()
        with patch.object(checker, "list_capacity_block_offerings") as mock_list:
            report = checker.find_capacity_blocks("gb300", regions=["us-east-1"])
        assert report["valid_instance_type"] is False
        assert "UltraServer" in report["recommendation"]
        mock_list.assert_not_called()

    def test_multi_region_multi_duration_dedupes_and_ranks(self):
        checker = _make_checker()

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            # Same offering id returned across two adjacent duration probes in
            # us-east-1; a different, cheaper one in us-west-2.
            if region == "us-east-1":
                return [
                    _enriched(
                        "us-east-1",
                        "us-east-1a",
                        "cbo-east",
                        duration_hours,
                        "2026-07-01T11:30:00",
                        fee_usd=duration_hours * 100,
                        gpu_hr=30.0,
                    )
                ]
            if region == "us-west-2":
                return [
                    _enriched(
                        "us-west-2",
                        "us-west-2a",
                        "cbo-west",
                        duration_hours,
                        "2026-07-02T11:30:00",
                        fee_usd=duration_hours * 50,
                        gpu_hr=10.0,
                    )
                ]
            return []

        with patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list):
            report = checker.find_capacity_blocks(
                "p5.48xlarge",
                regions=["us-east-1", "us-west-2", "eu-west-1"],
                min_duration_hours=24,
                max_duration_hours=48,
            )
        # cbo-east and cbo-west each appear once despite two duration probes.
        assert report["offerings_found"] == 2
        assert report["regions_with_offerings"] == ["us-east-1", "us-west-2"]
        assert report["best"]["offering_id"] == "cbo-west"  # cheaper per GPU-hr
        assert report["valid_instance_type"] is True
        assert "Found 2 Capacity Block offering(s)" in report["recommendation"]

    def test_longest_block_surfaced(self):
        checker = _make_checker()

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            return [
                _enriched(
                    "us-east-1",
                    "us-east-1a",
                    f"cbo-{duration_hours}",
                    duration_hours,
                    "2026-07-01T11:30:00",
                    fee_usd=duration_hours * 100,
                    gpu_hr=20.0,
                )
            ]

        with patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list):
            report = checker.find_capacity_blocks(
                "p5.48xlarge",
                regions=["us-east-1"],
                min_duration_hours=24,
                max_duration_hours=72,
                find_longest=True,
            )
        assert report["longest"]["duration_hours"] == 72

    def test_probe_exception_does_not_abort_sweep(self):
        checker = _make_checker()

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            if region == "us-east-1":
                raise RuntimeError("transient")
            return [
                _enriched(
                    "us-west-2",
                    "us-west-2a",
                    "cbo-west",
                    duration_hours,
                    "2026-07-02T11:30:00",
                    fee_usd=2400,
                    gpu_hr=12.5,
                )
            ]

        with patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list):
            report = checker.find_capacity_blocks("p5.48xlarge", regions=["us-east-1", "us-west-2"])
        assert report["offerings_found"] == 1
        assert report["regions_with_offerings"] == ["us-west-2"]

    def test_no_offerings_recommendation(self):
        checker = _make_checker()
        with patch.object(checker, "list_capacity_block_offerings", return_value=[]):
            report = checker.find_capacity_blocks("p5.48xlarge", regions=["us-east-1"])
        assert report["offerings_found"] == 0
        assert report["rejected_probes"] == []
        assert "No Capacity Block offerings" in report["recommendation"]
        assert "rejected" not in report["recommendation"]

    def test_latest_start_date_covers_the_whole_day(self):
        # A date-only --latest-start means "starting on or before that day";
        # blocks start at 11:30 UTC, so the bound is the end of the day. A
        # timestamp is passed through unchanged, and --earliest-start keeps
        # midnight.
        checker = _make_checker()
        with patch.object(checker, "list_capacity_block_offerings", return_value=[]) as mock_list:
            report = checker.find_capacity_blocks(
                "p5.48xlarge",
                regions=["us-east-1"],
                earliest_start="2026-07-01",
                latest_start="2026-07-10",
            )
        assert report["date_window"]["earliest_start"] == "2026-07-01T00:00:00+00:00"
        assert report["date_window"]["latest_start"] == "2026-07-10T23:59:59+00:00"
        assert mock_list.call_args.kwargs["latest_start"] == datetime(
            2026, 7, 10, 23, 59, 59, tzinfo=UTC
        )
        with patch.object(checker, "list_capacity_block_offerings", return_value=[]):
            report = checker.find_capacity_blocks(
                "p5.48xlarge", regions=["us-east-1"], latest_start="2026-07-10T09:00:00Z"
            )
        assert report["date_window"]["latest_start"] == "2026-07-10T09:00:00+00:00"

    def test_rejected_probes_are_reported_not_hidden(self):
        # EC2 refuses the long durations (the window cannot hold them) and
        # answers the short ones with nothing: the report names the refusal,
        # the longer duration it stopped, and the advice still follows.
        from cli.capacity import CapacityBlockRequestError

        checker = _make_checker()
        asked = []

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            asked.append((region, duration_hours))
            if duration_hours > 48:
                raise CapacityBlockRequestError(
                    region,
                    duration_hours,
                    "InvalidParameterValue",
                    "The end date is not valid. End date must not be later than Sun Nov 08.",
                )
            return []

        with patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list):
            report = checker.find_capacity_blocks(
                "p5.48xlarge",
                regions=["us-west-2", "us-east-1"],
                min_duration_hours=24,
                max_duration_hours=96,
            )

        assert report["offerings_found"] == 0
        # Each Region stops at its first refused duration: 96h is never asked.
        assert sorted(asked) == [
            ("us-east-1", 24),
            ("us-east-1", 48),
            ("us-east-1", 72),
            ("us-west-2", 24),
            ("us-west-2", 48),
            ("us-west-2", 72),
        ]
        assert report["rejected_probes"] == [
            {
                "region": "us-east-1",
                "duration_hours": 72,
                "error_code": "InvalidParameterValue",
                "error": "The end date is not valid. End date must not be later than Sun Nov 08.",
            },
            {
                "region": "us-west-2",
                "duration_hours": 72,
                "error_code": "InvalidParameterValue",
                "error": "The end date is not valid. End date must not be later than Sun Nov 08.",
            },
        ]
        assert report["skipped_probes"] == [
            {"region": "us-east-1", "duration_hours": 96},
            {"region": "us-west-2", "duration_hours": 96},
        ]
        recommendation = report["recommendation"]
        assert "No Capacity Block offerings for p5.48xlarge across 2 region(s)" in recommendation
        assert (
            "EC2 rejected 2 probe(s): InvalidParameterValue: The end date is not valid. "
            "End date must not be later than Sun Nov 08. "
            "[us-east-1 3d, us-west-2 3d]. "
            "2 longer duration probe(s) were not asked after a refusal." in recommendation
        )
        assert recommendation.endswith("or check back later.")

    def test_rejected_probes_noted_next_to_offerings(self):
        from cli.capacity import CapacityBlockRequestError

        checker = _make_checker()

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            if duration_hours == 48:
                raise CapacityBlockRequestError(
                    region, duration_hours, "InvalidParameterValue", "The duration is not valid."
                )
            return [
                _enriched(
                    region,
                    "us-east-1a",
                    "cbo-1",
                    24,
                    "2026-07-01T11:30:00",
                    fee_usd=2400,
                    gpu_hr=12.5,
                )
            ]

        with patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list):
            report = checker.find_capacity_blocks(
                "p5.48xlarge", regions=["us-east-1"], min_duration_hours=24, max_duration_hours=48
            )
        assert report["offerings_found"] == 1
        assert [r["duration_hours"] for r in report["rejected_probes"]] == [48]
        assert "Found 1 Capacity Block offering(s)" in report["recommendation"]
        assert report["recommendation"].endswith(
            "EC2 rejected 1 probe(s): InvalidParameterValue: The duration is not valid. "
            "[us-east-1 2d]."
        )

    def test_every_probe_rejected_raises(self):
        # The caller's parameters were refused everywhere (an invalid instance
        # count, say): nothing was searched, so the sweep fails loudly with
        # EC2's reason instead of reporting zero offerings.
        from cli.capacity import CapacityBlockRequestError, CapacityCheckError

        checker = _make_checker()

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            raise CapacityBlockRequestError(
                region,
                duration_hours,
                "InvalidParameterValue",
                "The instance count is not valid. Refer to the Capacity Blocks user guide.",
            )

        with (
            patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list),
            pytest.raises(CapacityCheckError) as excinfo,
        ):
            checker.find_capacity_blocks(
                "p5.48xlarge",
                regions=["us-east-1", "us-west-2", "eu-west-1"],
                instance_count=999,
                min_duration_days=1,
                max_duration_days=2,
            )
        text = str(excinfo.value)
        # Each Region's first refusal stops its longer duration.
        assert text.startswith(
            "EC2 rejected every Capacity Block probe for p5.48xlarge (3 across 3 region(s)); "
            "nothing was searched. 3 longer duration probe(s) were not asked after a refusal. "
            "InvalidParameterValue: The instance count is not valid."
        )
        assert text.endswith("[eu-west-1 1d, us-east-1 1d, us-west-2 1d]")

    def test_more_than_four_refusals_name_four_and_count_the_rest(self):
        from cli.capacity import CapacityBlockRequestError, CapacityCheckError

        checker = _make_checker()

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            raise CapacityBlockRequestError(
                region, duration_hours, "InvalidParameterValue", "The duration is not valid."
            )

        regions = ["eu-west-1", "eu-west-2", "us-east-1", "us-east-2", "us-west-2", "us-west-1"]
        with (
            patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list),
            pytest.raises(CapacityCheckError) as excinfo,
        ):
            checker.find_capacity_blocks("p5.48xlarge", regions=regions, duration_days=14)
        assert str(excinfo.value).endswith(
            "[eu-west-1 14d, eu-west-2 14d, us-east-1 14d, us-east-2 14d, +2 more]"
        )

    def test_a_region_asks_shortest_first_and_stops_at_its_first_refusal(self):
        from cli.capacity import CapacityBlockRequestError

        checker = _make_checker()
        asked = []

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            asked.append((region, duration_hours))
            if region == "us-east-1" and duration_hours > 7 * 24:
                raise CapacityBlockRequestError(
                    region, duration_hours, "InvalidParameterValue", "The duration is not valid."
                )
            return []

        with patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list):
            report = checker.find_capacity_blocks(
                "p5.48xlarge", regions=["us-east-1", "us-west-2"], find_longest=True
            )

        ladder = report["durations_probed_hours"]
        assert [h for r, h in asked if r == "us-east-1"] == [h for h in ladder if h <= 8 * 24]
        # A Region that answers every duration is asked the whole ladder.
        assert [h for r, h in asked if r == "us-west-2"] == ladder
        assert [p["duration_hours"] for p in report["skipped_probes"]] == [
            h for h in ladder if h > 8 * 24
        ]
        assert {p["region"] for p in report["skipped_probes"]} == {"us-east-1"}

    def test_a_failed_lookup_does_not_stop_the_longer_durations(self):
        # Throttling past the retry budget or a dropped connection says
        # nothing about the next duration, so the sweep goes on.
        from cli.capacity import CapacityBlockLookupError

        checker = _make_checker()
        asked = []

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            asked.append(duration_hours)
            if duration_hours == 48:
                raise CapacityBlockLookupError(
                    region, duration_hours, "RequestLimitExceeded", "Request limit exceeded."
                )
            return []

        with patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list):
            report = checker.find_capacity_blocks(
                "p5.48xlarge", regions=["us-east-1"], min_duration_hours=24, max_duration_hours=72
            )

        assert asked == [24, 48, 72]
        assert [p["duration_hours"] for p in report["rejected_probes"]] == [48]
        assert report["skipped_probes"] == []

    def test_regions_run_at_once_and_a_regions_durations_one_at_a_time(self):
        import threading
        import time

        checker = _make_checker()
        regions = ["us-east-1", "us-west-2", "eu-west-1"]
        barrier = threading.Barrier(len(regions), timeout=10)
        lock = threading.Lock()
        active: dict[str, int] = {}
        peak: dict[str, int] = {}
        first: set[str] = set()

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            with lock:
                active[region] = active.get(region, 0) + 1
                peak[region] = max(peak.get(region, 0), active[region])
                wait = region not in first
                first.add(region)
            try:
                # Each Region's first call waits for the others' first calls,
                # which only happens when the Regions overlap.
                if wait:
                    barrier.wait()
                time.sleep(0.005)
                return []
            finally:
                with lock:
                    active[region] -= 1

        with patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list):
            checker.find_capacity_blocks(
                "p5.48xlarge", regions=regions, min_duration_days=1, max_duration_days=4
            )

        assert not barrier.broken
        assert peak == dict.fromkeys(regions, 1)

    def test_a_failed_probe_is_reported_not_read_as_no_offerings(self, caplog):
        # A failed lookup (a denied permission, throttling past the retry
        # budget, any unexpected error) searched nothing: it is listed with
        # the other refused probes instead of vanishing into "no offerings".
        from cli.capacity import CapacityBlockLookupError, CapacityCheckError

        checker = _make_checker()

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            if region == "us-east-1":
                raise RuntimeError("transient")
            raise CapacityBlockLookupError(
                region, duration_hours, "UnauthorizedOperation", "not authorized"
            )

        with (
            patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list),
            pytest.raises(CapacityCheckError, match="EC2 rejected every Capacity Block"),
        ):
            checker.find_capacity_blocks("p5.48xlarge", regions=["us-east-1", "us-west-2"])
        assert "Capacity block probe failed" in caplog.text

        def west_fails(region, instance_type, *, instance_count, duration_hours, **kwargs):
            if region == "us-west-2":
                raise CapacityBlockLookupError(
                    region, duration_hours, "UnauthorizedOperation", "not authorized"
                )
            return []

        with patch.object(checker, "list_capacity_block_offerings", side_effect=west_fails):
            report = checker.find_capacity_blocks("p5.48xlarge", regions=["us-east-1", "us-west-2"])
        assert report["rejected_probes"] == [
            {
                "region": "us-west-2",
                "duration_hours": 24,
                "error_code": "UnauthorizedOperation",
                "error": "not authorized",
            }
        ]
        assert "EC2 rejected 1 probe(s): UnauthorizedOperation" in report["recommendation"]

    def test_default_regions_discovered_when_omitted(self):
        checker = _make_checker()
        with (
            patch("cli.aws_client.get_aws_client") as mock_get,
            patch.object(checker, "list_capacity_block_offerings", return_value=[]),
        ):
            mock_get.return_value.discover_regional_stacks.return_value = {"us-east-1": MagicMock()}
            report = checker.find_capacity_blocks("p5.48xlarge")
        assert report["regions_checked"] == ["us-east-1"]

    def test_acceptance_scenario_p6_b200_four_regions(self):
        """One call answers the motivating scenario end-to-end."""
        checker = _make_checker()

        def fake_list(region, instance_type, *, instance_count, duration_hours, **kwargs):
            assert instance_type == "p6-b200.48xlarge"  # alias normalized
            # Only us-east-2 has a 63-day block in the window.
            if region == "us-east-2" and duration_hours == 63 * 24:
                return [
                    _enriched(
                        "us-east-2",
                        "us-east-2a",
                        "cbo-b200",
                        63 * 24,
                        "2026-07-03T11:30:00",
                        fee_usd=63 * 24 * 200,
                        gpu_hr=25.0,
                    )
                ]
            return []

        with patch.object(checker, "list_capacity_block_offerings", side_effect=fake_list):
            report = checker.find_capacity_blocks(
                "p6-b200",
                regions=["us-east-1", "us-east-2", "us-west-2", "eu-west-1"],
                instance_count=1,
                min_duration_days=1,
                max_duration_days=63,
                earliest_start="2026-07-01",
                latest_start="2026-07-10",
            )
        assert report["instance_type"] == "p6-b200.48xlarge"
        assert report["valid_instance_type"] is True
        assert report["offerings_found"] == 1
        assert report["best"]["region"] == "us-east-2"
        assert report["best"]["price_per_gpu_hour"] == 25.0
        assert report["date_window"]["earliest_start"].startswith("2026-07-01")
        assert report["date_window"]["latest_start"].startswith("2026-07-10")
        # The 63-day duration was among those probed.
        assert 63 * 24 in report["durations_probed_hours"]


# =============================================================================
# CapacityChecker.check_reservation_availability — multi-region + date window
# =============================================================================


class TestCheckReservationAvailabilityEnhanced:
    def test_explicit_regions_list_queried_in_parallel(self):
        checker = _make_checker()

        def fake_res(region, instance_type=None):
            if region == "us-west-2":
                return [{"available_instances": 1, "total_instances": 2}]
            return []

        checker.list_capacity_reservations = MagicMock(side_effect=fake_res)
        checker.list_capacity_block_offerings = MagicMock(return_value=[])

        result = checker.check_reservation_availability(
            "p5.48xlarge",
            regions=["us-east-1", "us-west-2", "eu-west-1"],
            include_capacity_blocks=False,
        )
        assert result["regions_checked"] == ["us-east-1", "us-west-2", "eu-west-1"]
        assert result["odcr"]["total_available_instances"] == 1
        # One ODCR query per region.
        assert checker.list_capacity_reservations.call_count == 3

    def test_block_duration_days_overrides_hours(self):
        checker = _make_checker()
        checker.list_capacity_reservations = MagicMock(return_value=[])
        captured = {}

        def fake_blocks(region, instance_type, instance_count, duration_hours, **kwargs):
            captured["duration_hours"] = duration_hours
            captured["earliest_start"] = kwargs.get("earliest_start")
            return []

        checker.list_capacity_block_offerings = MagicMock(side_effect=fake_blocks)
        result = checker.check_reservation_availability(
            "p5.48xlarge",
            regions=["us-east-1"],
            block_duration_days=14,
            earliest_start="2026-07-01",
        )
        assert captured["duration_hours"] == 14 * 24
        assert captured["earliest_start"] == datetime(2026, 7, 1, tzinfo=UTC)
        assert result["capacity_blocks"]["duration_hours"] == 14 * 24
        assert result["capacity_blocks"]["date_window"]["earliest_start"].startswith("2026-07-01")

    def test_cheapest_block_uses_parsed_fee(self):
        checker = _make_checker()
        checker.list_capacity_reservations = MagicMock(return_value=[])
        checker.list_capacity_block_offerings = MagicMock(
            return_value=[
                {
                    "offering_id": "cbo-1",
                    "availability_zone": "us-east-1a",
                    "upfront_fee": "5000.00",
                    "upfront_fee_usd": 5000.0,
                    "region": "us-east-1",
                },
                {
                    "offering_id": "cbo-2",
                    "availability_zone": "us-east-1b",
                    "upfront_fee": "3000.00",
                    "upfront_fee_usd": 3000.0,
                    "region": "us-east-1",
                },
            ]
        )
        result = checker.check_reservation_availability("p5.48xlarge", regions=["us-east-1"])
        assert result["capacity_blocks"]["has_offerings"] is True
        assert "$3000.0" in result["recommendation"]


# =============================================================================
# CLI — gco capacity find-blocks + reservation-check options
# =============================================================================


class TestFindBlocksCLI:
    def _report(self, **overrides):
        report = {
            "instance_type": "p6-b200.48xlarge",
            "requested_instance_type": "p6-b200",
            "valid_instance_type": True,
            "known_instance_type": True,
            "note": "Interpreted 'p6-b200' as 'p6-b200.48xlarge'.",
            "instance_count": 1,
            "regions_checked": ["us-east-1", "us-west-2"],
            "durations_probed_hours": [24, 48, 63 * 24],
            "durations_probed_days": [1.0, 2.0, 63.0],
            "date_window": {
                "earliest_start": "2026-07-01T00:00:00+00:00",
                "latest_start": "2026-07-10T00:00:00+00:00",
            },
            "offerings_found": 1,
            "offerings": [
                _enriched(
                    "us-east-1",
                    "us-east-1a",
                    "cbo-1",
                    63 * 24,
                    "2026-07-03T11:30:00",
                    302400.0,
                    25.0,
                )
            ],
            "ranked": [],
            "best": _enriched(
                "us-east-1",
                "us-east-1a",
                "cbo-1",
                63 * 24,
                "2026-07-03T11:30:00",
                302400.0,
                25.0,
            ),
            "longest": None,
            "regions_with_offerings": ["us-east-1"],
            "recommendation": "Found 1 Capacity Block offering(s) for p6-b200.48xlarge.",
        }
        report.update(overrides)
        return report

    @patch("cli.commands.capacity_cmd.get_capacity_checker")
    @patch("cli.commands.capacity_cmd.get_output_formatter")
    def test_find_blocks_table(self, mock_fmt_fn, mock_checker_fn):
        from cli.main import cli

        mock_fmt_fn.return_value = MagicMock()
        mock_checker_fn.return_value.find_capacity_blocks.return_value = self._report()

        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "capacity",
                "find-blocks",
                "-i",
                "p6-b200",
                "-r",
                "us-east-1",
                "-r",
                "us-west-2",
                "--min-duration-days",
                "1",
                "--max-duration-days",
                "63",
                "--earliest-start",
                "2026-07-01",
                "--latest-start",
                "2026-07-10",
            ],
        )
        assert result.exit_code == 0
        assert "us-east-1a" in result.output
        assert "$/GPU-hr" in result.output
        # Verify the checker received the parsed kwargs.
        call = mock_checker_fn.return_value.find_capacity_blocks.call_args
        assert call.kwargs["regions"] == ["us-east-1", "us-west-2"]
        assert call.kwargs["min_duration_days"] == 1
        assert call.kwargs["max_duration_days"] == 63
        assert call.kwargs["earliest_start"] == "2026-07-01"

    @patch("cli.commands.capacity_cmd.get_capacity_checker")
    @patch("cli.commands.capacity_cmd.get_output_formatter")
    def test_find_blocks_invalid_type(self, mock_fmt_fn, mock_checker_fn):
        from cli.main import cli

        mock_fmt_fn.return_value = MagicMock()
        mock_checker_fn.return_value.find_capacity_blocks.return_value = self._report(
            valid_instance_type=False,
            offerings=[],
            best=None,
            recommendation="gb300 is not a standalone EC2 instance type.",
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["capacity", "find-blocks", "-i", "gb300"])
        assert result.exit_code == 0
        assert "not a standalone EC2 instance type" in result.output

    @patch("cli.commands.capacity_cmd.get_capacity_checker")
    @patch("cli.commands.capacity_cmd.get_output_formatter")
    def test_find_blocks_no_offerings(self, mock_fmt_fn, mock_checker_fn):
        from cli.main import cli

        mock_fmt_fn.return_value = MagicMock()
        mock_checker_fn.return_value.find_capacity_blocks.return_value = self._report(
            offerings_found=0,
            offerings=[],
            best=None,
            regions_with_offerings=[],
            recommendation="No Capacity Block offerings for p6-b200.48xlarge ...",
        )
        runner = CliRunner()
        result = runner.invoke(cli, ["capacity", "find-blocks", "-i", "p6-b200", "-r", "us-east-1"])
        assert result.exit_code == 0
        assert "No Capacity Block offerings" in result.output
        assert "rejected" not in result.output

    @patch("cli.commands.capacity_cmd.get_capacity_checker")
    @patch("cli.commands.capacity_cmd.get_output_formatter")
    def test_find_blocks_table_names_rejected_probes(self, mock_fmt_fn, mock_checker_fn):
        # Two regions x three durations = six probes; EC2 refused the 63-day
        # ones. The table says so, grouped by reason, before the rows the
        # accepted probes produced.
        from cli.main import cli

        mock_fmt_fn.return_value = MagicMock()
        rejected = [
            {
                "region": region,
                "duration_hours": 63 * 24,
                "error_code": "InvalidParameterValue",
                "error": "The end date is not valid. End date must not be later than Sun Nov 08.",
            }
            for region in ("us-east-1", "us-west-2")
        ]
        mock_checker_fn.return_value.find_capacity_blocks.return_value = self._report(
            rejected_probes=rejected
        )
        runner = CliRunner()
        result = runner.invoke(cli, ["capacity", "find-blocks", "-i", "p6-b200", "-r", "us-east-1"])
        assert result.exit_code == 0
        assert "⚠  EC2 rejected 2 of 6 probe(s); their results are missing:" in result.output
        assert (
            "InvalidParameterValue: The end date is not valid. End date must not be later than "
            "Sun Nov 08." in result.output
        )
        assert "probes: us-east-1 63d, us-west-2 63d" in result.output
        # The accepted probes' offerings still render.
        assert "cbo-1" not in result.output  # ids are not a table column
        assert "us-east-1a" in result.output

    @patch("cli.commands.capacity_cmd.get_capacity_checker")
    @patch("cli.commands.capacity_cmd.get_output_formatter")
    def test_find_blocks_table_names_the_durations_not_asked(self, mock_fmt_fn, mock_checker_fn):
        from cli.main import cli

        mock_fmt_fn.return_value = MagicMock()
        rejected = [
            {
                "region": "us-east-1",
                "duration_hours": 8 * 24,
                "error_code": "InvalidParameterValue",
                "error": "The duration is not valid.",
            }
        ]
        skipped = [{"region": "us-east-1", "duration_hours": d * 24} for d in (9, 10, 14)]
        skipped.append({"region": "us-west-2", "duration_hours": 21 * 24})
        mock_checker_fn.return_value.find_capacity_blocks.return_value = self._report(
            rejected_probes=rejected, skipped_probes=skipped
        )
        result = CliRunner().invoke(
            cli, ["capacity", "find-blocks", "-i", "p6-b200", "-r", "us-east-1"]
        )

        assert result.exit_code == 0, result.output
        assert "ℹ  4 longer duration probe(s) not asked after that refusal:" in result.output
        assert "us-east-1: 9-14d" in result.output
        assert "us-west-2: 21d" in result.output

    @patch("cli.commands.capacity_cmd.get_capacity_checker")
    @patch("cli.commands.capacity_cmd.get_output_formatter")
    def test_find_blocks_every_probe_rejected_exits_nonzero(self, mock_fmt_fn, mock_checker_fn):
        from cli.capacity import CapacityCheckError
        from cli.main import cli

        fmt = MagicMock()
        mock_fmt_fn.return_value = fmt
        mock_checker_fn.return_value.find_capacity_blocks.side_effect = CapacityCheckError(
            "EC2 rejected every Capacity Block probe for p5.48xlarge (2 across 1 region(s)); "
            "nothing was searched. InvalidParameterValue: The instance count is not valid. "
            "[us-east-1 1d, us-east-1 2d]"
        )
        runner = CliRunner()
        result = runner.invoke(
            cli, ["capacity", "find-blocks", "-i", "p5.48xlarge", "-r", "us-east-1", "-c", "999"]
        )
        assert result.exit_code == 1
        message = error_messages(result, fmt)[-1]
        assert message.startswith(
            "Failed to find capacity blocks: EC2 rejected every Capacity Block probe"
        )
        assert "The instance count is not valid" in message

    @patch("cli.commands.capacity_cmd.get_capacity_checker")
    @patch("cli.commands.capacity_cmd.get_output_formatter")
    def test_find_blocks_json(self, mock_fmt_fn, mock_checker_fn):
        from cli.main import cli

        fmt = MagicMock()
        mock_fmt_fn.return_value = fmt
        report = self._report()
        mock_checker_fn.return_value.find_capacity_blocks.return_value = report

        runner = CliRunner()
        result = runner.invoke(
            cli, ["--output", "json", "capacity", "find-blocks", "-i", "p6-b200", "-r", "us-east-1"]
        )
        assert result.exit_code == 0
        fmt.print.assert_called_once_with(report)

    @patch("cli.commands.capacity_cmd.get_capacity_checker")
    @patch("cli.commands.capacity_cmd.get_output_formatter")
    def test_find_blocks_error(self, mock_fmt_fn, mock_checker_fn):
        from cli.main import cli

        mock_fmt_fn.return_value = MagicMock()
        mock_checker_fn.return_value.find_capacity_blocks.side_effect = RuntimeError("boom")
        runner = CliRunner()
        result = runner.invoke(cli, ["capacity", "find-blocks", "-i", "p6-b200"])
        assert result.exit_code == 1

    @patch("cli.commands.capacity_cmd.get_capacity_checker")
    @patch("cli.commands.capacity_cmd.get_output_formatter")
    def test_reservation_check_multi_region_and_dates(self, mock_fmt_fn, mock_checker_fn):
        from cli.main import cli

        mock_fmt_fn.return_value = MagicMock()
        mock_checker_fn.return_value.check_reservation_availability.return_value = {
            "instance_type": "p5.48xlarge",
            "min_count_requested": 1,
            "regions_checked": ["us-east-1", "us-west-2"],
            "odcr": {
                "total_reserved_instances": 0,
                "total_available_instances": 0,
                "has_availability": False,
                "reservations": [],
            },
            "capacity_blocks": {
                "offerings_found": 0,
                "has_offerings": False,
                "duration_hours": 336,
                "date_window": {"earliest_start": None, "latest_start": None},
                "offerings": [],
            },
            "recommendation": "No reserved capacity",
        }
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "capacity",
                "reservation-check",
                "-i",
                "p5.48xlarge",
                "-r",
                "us-east-1",
                "-r",
                "us-west-2",
                "--block-duration-days",
                "14",
                "--earliest-start",
                "2026-07-01",
            ],
        )
        assert result.exit_code == 0
        call = mock_checker_fn.return_value.check_reservation_availability.call_args
        assert call.kwargs["regions"] == ["us-east-1", "us-west-2"]
        assert call.kwargs["block_duration_days"] == 14
        assert call.kwargs["earliest_start"] == "2026-07-01"


# =============================================================================
# MCP — find_capacity_blocks + reservation_check argv translation
# =============================================================================

import gco_mcp.run_mcp as run_mcp  # noqa: E402


class TestMCPCapacitySweepTools:
    def test_find_capacity_blocks_argv(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.find_capacity_blocks(
                "p6-b200",
                regions=["us-east-1", "us-east-2", "us-west-2", "eu-west-1"],
                min_duration_days=1,
                max_duration_days=63,
                earliest_start="2026-07-01",
                latest_start="2026-07-10",
            )
            cmd = mock.call_args[0][0]
            assert "find-blocks" in cmd
            assert "p6-b200" in cmd
            assert cmd.count("-r") == 4
            assert "eu-west-1" in cmd
            assert "--min-duration-days" in cmd
            assert "63" in cmd
            assert "--earliest-start" in cmd
            assert "2026-07-01" in cmd

    def test_find_capacity_blocks_find_longest(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.find_capacity_blocks("p5.48xlarge", regions=["us-east-1"], find_longest=True)
            cmd = mock.call_args[0][0]
            assert "--find-longest" in cmd

    def test_find_capacity_blocks_count_and_hours(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.find_capacity_blocks(
                "p5.48xlarge",
                count=2,
                duration_hours=48,
                min_duration_hours=24,
                max_duration_hours=72,
            )
            cmd = mock.call_args[0][0]
            assert cmd[cmd.index("-c") : cmd.index("-c") + 2] == ["-c", "2"]
            assert "--duration-hours" in cmd
            assert "--min-duration-hours" in cmd
            assert "--max-duration-hours" in cmd

    def test_reservation_check_regions_list_and_dates(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.reservation_check(
                "p5.48xlarge",
                regions=["us-east-1", "us-west-2"],
                block_duration_days=14,
                earliest_start="2026-07-01",
                latest_start="2026-07-10",
            )
            cmd = mock.call_args[0][0]
            assert "reservation-check" in cmd
            assert cmd.count("-r") == 2
            assert "--block-duration-days" in cmd
            assert "--earliest-start" in cmd
            assert "--latest-start" in cmd

    def test_reservation_check_single_region(self):
        with patch("gco_mcp.cli_runner.subprocess.run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="{}", stderr="")
            run_mcp.reservation_check("p4d.24xlarge", regions=["us-east-1"], block_duration=48)
            cmd = mock.call_args[0][0]
            assert cmd.count("-r") == 1
            assert "us-east-1" in cmd
            assert "--block-duration" in cmd
            assert "48" in cmd
