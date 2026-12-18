"""`gco capacity stay-or-move` and `cli/capacity/stay_or_move.py`: whether to wait for capacity where a job's data is or move the data, priced per Region from the transfer, the copy's storage, the compute and the wait, with the break-even wait against staying.

The storage prices come from Price List products shaped like real
``GetProducts`` answers (S3 Standard under ``AmazonS3``, Deep Archive under
``AmazonS3GlacierDeepArchive``, each usage type carrying its Region prefix
outside us-east-1); the transfer prices, the On-Demand prices and the
Capacity Block search are stubs, and the CLI tests patch every AWS read, so
nothing reaches AWS. The scenarios check the model's arithmetic: totals, the
break-even in days (size-independent when only storage prices the wait), the
answers that are not a number of days, unknown prices kept unknown, and the
table and JSON output.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cli.capacity import stay_or_move
from cli.capacity.data_locality import DataInput
from cli.capacity.stay_or_move import (
    BREAK_EVEN_ANY_WAIT,
    BREAK_EVEN_DAYS,
    BREAK_EVEN_NEVER,
    BREAK_EVEN_UNKNOWN,
    COMPUTE_CAPACITY_BLOCK,
    COMPUTE_NOT_PRICED,
    COMPUTE_ON_DEMAND,
    DAYS_PER_MONTH,
    WAIT_CAPACITY_BLOCK,
    WAIT_GIVEN,
    WAIT_NOW,
    WAIT_UNKNOWN,
    BlockSearch,
    StoragePriceList,
    block_duration_hours,
    check_inputs,
    data_regions,
    earliest_blocks,
    format_days,
    plan_stay_or_move,
    report_lines,
    search_capacity_blocks,
    storage_price,
)

EAST = "us-east-1"
OHIO = "us-east-2"
WEST = "us-west-2"
IRELAND = "eu-west-1"
NOW = datetime(2026, 12, 18, tzinfo=UTC)
TOKENS = DataInput("s3://train-data/tokens/", (EAST,), 10_000.0)
HOURLY = {EAST: 50.0, OHIO: 50.0, WEST: 50.0, IRELAND: 60.0}


class _Transfers:
    """``TransferPriceList`` as the planner uses it: $0.02 per GB, $0.01 between the US East Regions."""

    def __init__(self, prices: dict[tuple[str, str], float | None] | None = None) -> None:
        self.prices = prices
        self.notes: list[str] = []

    def per_gb(self, source: str, destination: str) -> float | None:
        if source == destination:
            return 0.0
        if self.prices is not None:
            return self.prices.get((source, destination))
        return 0.01 if {source, destination} == {EAST, OHIO} else 0.02


class _Storage:
    """``StoragePriceList`` with one S3 Standard and one Deep Archive price everywhere."""

    def __init__(
        self,
        standard: float | None = 0.023,
        deep_archive: float | None = 0.001,
        *,
        unknown_in: tuple[str, ...] = (),
    ) -> None:
        self._standard = standard
        self._deep_archive = deep_archive
        self._unknown_in = unknown_in
        self.notes: list[str] = []

    def standard(self, region: str) -> float | None:
        return None if region in self._unknown_in else self._standard

    def deep_archive(self, region: str) -> float | None:
        return None if region in self._unknown_in else self._deep_archive


def _plan(
    inputs: list[DataInput] | None = None,
    regions: tuple[str, ...] = (WEST, OHIO, IRELAND),
    **kwargs: Any,
) -> stay_or_move.StayOrMove:
    """The comparison of ``inputs`` (the 10,000 GB of tokens) on 2 x p5.48xlarge for a day."""
    arguments: dict[str, Any] = {
        "instance_type": "p5.48xlarge",
        "instance_count": 2,
        "hours": 24.0,
        "transfer_prices": _Transfers(),
        "storage_prices": _Storage(),
        "hourly_price": lambda _type, region: HOURLY.get(region),
        "now": NOW,
    }
    arguments.update(kwargs)
    return plan_stay_or_move(inputs or [TOKENS], regions, **arguments)


#: The copy's S3 Standard storage for a one-day job: 10,000 GB at $0.023 a GB-month.
COPY = 10_000 * 0.023 * 24 / 730


# ---------------------------------------------------------------------------
# Storage prices from the AWS Price List
# ---------------------------------------------------------------------------


def _storage_product(usage: str, *tiers: tuple[str, str]) -> str:
    """One ``GetProducts`` document: a storage product and its tiered On-Demand prices."""
    dimensions = {
        f"dim{index}": {"beginRange": begin, "unit": "GB-Mo", "pricePerUnit": {"USD": usd}}
        for index, (begin, usd) in enumerate(tiers)
    }
    return json.dumps(
        {
            "product": {"productFamily": "Storage", "attributes": {"usagetype": usage}},
            "terms": {"OnDemand": {"term": {"priceDimensions": dimensions}}},
        }
    )


def test_storage_price_takes_the_first_tier_of_the_product_with_the_usage_type() -> None:
    answer = [
        "not json",
        json.dumps({"product": {}}),
        _storage_product("USW2-Annotation-TimedStorage-ByteHrs", ("0", "0.5")),
        _storage_product("USW2-TimedStorage-ByteHrs", ("512000", "0.021"), ("0", "0.023")),
    ]
    assert storage_price(answer, "TimedStorage-ByteHrs") == 0.023
    # us-east-1's usage types carry no Region prefix.
    assert (
        storage_price(
            [_storage_product("TimedStorage-ByteHrs", ("0", "0.023"))], "TimedStorage-ByteHrs"
        )
        == 0.023
    )
    assert storage_price(answer[:3], "TimedStorage-ByteHrs") is None
    # A matching product without prices is passed over.
    empty = json.loads(_storage_product("TimedStorage-ByteHrs"))
    assert storage_price([empty], "TimedStorage-ByteHrs") is None


def _pricing_client(*answers: Any) -> MagicMock:
    client = MagicMock()
    client.get_products.side_effect = list(answers)
    return client


def test_storage_price_list_asks_once_per_class_and_region() -> None:
    client = _pricing_client(
        {"PriceList": [_storage_product("USW2-TimedStorage-ByteHrs", ("0", "0.023"))]},
        {"PriceList": [_storage_product("USW2-TimedStorage-GDA-ByteHrs", ("0", "0.00099"))]},
        {"PriceList": []},
    )
    prices = StoragePriceList(lambda: client)
    assert prices.standard(WEST) == 0.023
    assert prices.standard(WEST) == 0.023
    assert prices.deep_archive(WEST) == 0.00099
    assert prices.standard(IRELAND) is None
    assert prices.standard(IRELAND) is None
    assert [call.kwargs for call in client.get_products.call_args_list] == [
        {
            "ServiceCode": service,
            "Filters": [
                {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
                {"Type": "TERM_MATCH", "Field": "volumeType", "Value": volume},
            ],
            "MaxResults": 100,
        }
        for service, region, volume in (
            ("AmazonS3", WEST, "Standard"),
            ("AmazonS3GlacierDeepArchive", WEST, "Glacier Deep Archive"),
            ("AmazonS3", IRELAND, "Standard"),
        )
    ]
    assert prices.notes == ["The AWS Price List has no S3 Standard storage price for eu-west-1"]


def test_storage_price_list_stops_asking_after_a_refusal() -> None:
    client = _pricing_client(RuntimeError("AccessDenied"))
    prices = StoragePriceList(lambda: client)
    assert prices.standard(WEST) is None
    assert prices.deep_archive(OHIO) is None
    assert client.get_products.call_count == 1
    assert prices.notes == [
        "S3 storage prices are unknown: the AWS Price List could not be read (AccessDenied)"
    ]


def test_storage_price_list_reads_the_price_list_endpoint_by_default() -> None:
    with patch("cli.capacity.stay_or_move.boto3.client") as client:
        client.return_value.get_products.return_value = {"PriceList": []}
        assert StoragePriceList().standard(EAST) is None
    client.assert_called_once_with("pricing", region_name="us-east-1")


# ---------------------------------------------------------------------------
# Capacity Blocks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hours", "block"),
    [(1, 24), (24, 24), (24.5, 48), (14 * 24, 14 * 24), (15 * 24, 21 * 24), (200 * 24, 182 * 24)],
)
def test_a_job_is_priced_as_the_shortest_block_that_covers_it(hours: float, block: int) -> None:
    assert block_duration_hours(hours) == block


def _offering(region: str, start: str | None, fee: Any = 1000.0) -> dict[str, Any]:
    return {"region": region, "start_date": start, "upfront_fee_usd": fee}


def test_earliest_blocks_keeps_each_regions_first_start_and_the_cheaper_on_a_tie() -> None:
    later = _offering(EAST, "2026-12-25T11:30:00+00:00", 900.0)
    first = _offering(EAST, "2026-12-20T11:30:00+00:00", 1200.0)
    tie_cheaper = _offering(EAST, "2026-12-20T11:30:00+00:00", 1100.0)
    no_fee = _offering(WEST, "2026-12-21T11:30:00", None)
    priced = _offering(WEST, "2026-12-21T11:30:00+00:00", 5000.0)
    skipped = [
        _offering("", "2026-12-19T00:00:00+00:00"),
        _offering(OHIO, None),
        _offering(OHIO, "next week"),
    ]
    earliest = earliest_blocks([first, later, tie_cheaper, no_fee, priced, *skipped])
    # A start without a zone is UTC, so the two us-west-2 blocks start together.
    assert earliest == {EAST: tie_cheaper, WEST: priced}


def test_search_capacity_blocks_asks_for_one_block_and_keeps_each_refusal() -> None:
    find = MagicMock(
        return_value={
            "valid_instance_type": True,
            "offerings": [_offering(WEST, "2026-12-20T00:00:00+00:00")],
            "rejected_probes": [
                {"region": OHIO, "duration_hours": 72, "error_code": "Unsupported", "error": "no"}
            ],
        }
    )
    search = search_capacity_blocks(
        find, "p5.48xlarge", [EAST, OHIO, WEST], instance_count=2, hours=60
    )
    find.assert_called_once_with(
        "p5.48xlarge", [EAST, OHIO, WEST], instance_count=2, duration_hours=72
    )
    assert search == BlockSearch(
        72, {WEST: _offering(WEST, "2026-12-20T00:00:00+00:00")}, {OHIO: "Unsupported: no"}
    )


def test_search_capacity_blocks_says_why_it_found_nothing() -> None:
    invalid = MagicMock(return_value={"valid_instance_type": False, "recommendation": "not a type"})
    assert search_capacity_blocks(invalid, "x9", [EAST], instance_count=1, hours=24).notes == (
        "not a type",
    )
    silent = MagicMock(return_value={"valid_instance_type": False})
    assert search_capacity_blocks(silent, "x9", [EAST], instance_count=1, hours=24).notes == (
        "x9 has no Capacity Blocks",
    )
    failed = MagicMock(side_effect=RuntimeError("every probe refused"))
    search = search_capacity_blocks(failed, "p5.48xlarge", [EAST], instance_count=1, hours=5000)
    assert search == BlockSearch(
        4368,
        notes=(
            "A Capacity Block lasts at most 182 days; the job is priced as one block of that length",
            "Capacity Blocks could not be searched: every probe refused",
        ),
    )


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def test_data_regions_are_the_regions_holding_every_input() -> None:
    dataset = DataInput("dataset:imagenet", (EAST, WEST), 150.0, dataset="imagenet")
    assert data_regions([dataset]) == [EAST, WEST]
    assert data_regions([dataset, TOKENS]) == [EAST]
    assert data_regions([TOKENS, DataInput("s3://eval/", (WEST,), 1.0)]) == []
    assert data_regions([]) == []


@pytest.mark.parametrize(
    ("inputs", "message"),
    [
        ([], "Name the job's input data with --data or --dataset"),
        (
            [
                DataInput(
                    "s3://gone/",
                    notes=("s3://gone/: Region unknown, bucket gone does not exist; not weighed",),
                )
            ],
            "s3://gone/: Region unknown, bucket gone does not exist",
        ),
        ([DataInput("s3://quiet/")], "s3://quiet/: Region unknown"),
        (
            [
                DataInput(
                    "s3://locked/",
                    (EAST,),
                    notes=(
                        "s3://locked/: size unknown, the objects could not be listed (AccessDenied)",
                    ),
                )
            ],
            "s3://locked/: size unknown, the objects could not be listed (AccessDenied); "
            "pass --data-size-gb to give it",
        ),
        (
            [DataInput("s3://unsized/", (EAST,))],
            "s3://unsized/: size unknown; pass --data-size-gb to give it",
        ),
    ],
    ids=[
        "none",
        "region-unknown",
        "region-unknown-no-note",
        "size-unknown",
        "size-unknown-no-note",
    ],
)
def test_inputs_without_a_region_or_a_size_are_refused(
    inputs: list[DataInput], message: str
) -> None:
    with pytest.raises(ValueError, match=re.escape(message)) as excinfo:
        check_inputs(inputs)
    assert str(excinfo.value) == message


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"instance_count": 0}, "The instance count must be 1 or more, not 0"),
        ({"hours": 0.0}, "The job must run for more than 0 hours, not 0.0"),
        ({"delay_per_day": -1.0}, "A wait, a copy time or a delay cost cannot be negative"),
        ({"wait_days": -1.0}, "A wait, a copy time or a delay cost cannot be negative"),
        (
            {"wait_days": 1.0, "block_search": BlockSearch(24)},
            "Give the wait or search Capacity Blocks for it, not both",
        ),
        ({"after_job": "shred"}, "After the job the data is one of keep, archive, delete"),
    ],
)
def test_arguments_out_of_range_are_refused(arguments: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)) as excinfo:
        _plan(**arguments)
    assert str(excinfo.value) == message


# ---------------------------------------------------------------------------
# The comparison
# ---------------------------------------------------------------------------


def _by_region(plan: stay_or_move.StayOrMove) -> dict[str, stay_or_move.Option]:
    return {option.region: option for option in plan.options}


def test_a_given_wait_and_delay_cost_price_every_option_and_pick_the_cheapest() -> None:
    plan = _plan(wait_days=5.0, delay_per_day=100.0)
    options = _by_region(plan)
    assert list(options) == [EAST, WEST, OHIO, IRELAND]
    stay = options[EAST]
    assert (stay.holds_data, stay.gb_to_move, stay.moving_usd) == (True, 0.0, 0.0)
    assert (stay.compute_basis, stay.compute_usd) == (COMPUTE_ON_DEMAND, 2400.0)
    assert (stay.wait_basis, stay.wait_days, stay.start_days) == (WAIT_GIVEN, 5.0, 5.0)
    assert (stay.waiting_usd, stay.total_usd, stay.break_even) == (500.0, 2900.0, None)
    west = options[WEST]
    assert (west.gb_to_move, west.transfer_usd) == (10_000.0, 200.0)
    assert west.copy_storage_usd == pytest.approx(COPY)
    assert west.moving_usd == pytest.approx(200 + COPY)
    assert (west.wait_basis, west.wait_days, west.start_days, west.waiting_usd) == (
        WAIT_NOW,
        0.0,
        0.0,
        0.0,
    )
    assert west.total_usd == pytest.approx(2600 + COPY)
    # Staying costs 100 a day; the move costs its transfer and copy more.
    assert west.break_even == BREAK_EVEN_DAYS
    assert west.break_even_days == pytest.approx((200 + COPY) / 100)
    assert options[OHIO].break_even_days == pytest.approx((100 + COPY) / 100)
    # eu-west-1's compute costs 480 more, which the wait has to make up too.
    assert options[IRELAND].break_even_days == pytest.approx((200 + COPY + 480) / 100)
    assert (plan.stay_region, plan.recommendation, plan.recommended_region) == (EAST, "move", OHIO)
    assert (plan.wait_source, plan.hold_per_day_usd, plan.waiting_per_day_usd) == (
        "given",
        0.0,
        100.0,
    )
    assert plan.notes == (
        "Regions that do not hold the data are taken to have capacity now: check them with "
        "gco capacity check or recommend-region",
    )


def test_without_a_wait_the_break_even_says_how_long_staying_pays() -> None:
    plan = _plan()
    options = _by_region(plan)
    assert (options[EAST].wait_basis, options[EAST].start_days, options[EAST].total_usd) == (
        WAIT_UNKNOWN,
        None,
        None,
    )
    # Nothing prices the wait, so every move costs more at any wait.
    assert {options[region].break_even for region in (WEST, OHIO, IRELAND)} == {BREAK_EVEN_ANY_WAIT}
    assert (plan.wait_source, plan.recommendation, plan.recommended_region) == (None, None, None)
    assert plan.notes[1:] == (
        "The wait for capacity in us-east-1 is unknown: give it with --wait-days (such as when a "
        "future-dated On-Demand Capacity Reservation would start) or search --capacity-blocks "
        "for a recommendation",
        "Nothing prices the wait (no --delay-cost-per-day, and the data stays in S3 Standard), "
        "so waiting costs nothing here",
    )


def test_when_only_storage_prices_the_wait_the_break_even_does_not_depend_on_size() -> None:
    def break_even(gb: float, after_job: str) -> float:
        plan = _plan(
            [DataInput("s3://train-data/tokens/", (EAST,), gb)], (WEST,), after_job=after_job
        )
        assert plan.hold_per_day_usd == pytest.approx(
            gb * (0.023 - (0.001 if after_job == "archive" else 0.0)) / DAYS_PER_MONTH
        )
        days = _by_region(plan)[WEST].break_even_days
        assert days is not None
        return days

    # A month's days times what moving a GB costs, over what holding it a month costs.
    archived = DAYS_PER_MONTH * (0.02 + 0.023 * 24 / 730) / 0.022
    assert [break_even(gb, "archive") for gb in (1_000, 100_000)] == pytest.approx([archived] * 2)
    deleted = DAYS_PER_MONTH * (0.02 + 0.023 * 24 / 730) / 0.023
    assert break_even(5_000, "delete") == pytest.approx(deleted)


def test_a_delay_cost_makes_the_break_even_grow_with_the_data_toward_the_storage_figure() -> None:
    def break_even(gb: float) -> float:
        inputs = [DataInput("s3://train-data/tokens/", (EAST,), gb)]
        days = _by_region(_plan(inputs, (WEST,), after_job="archive", delay_per_day=100.0))[
            WEST
        ].break_even_days
        assert days is not None
        return days

    storage_only = DAYS_PER_MONTH * (0.02 + 0.023 * 24 / 730) / 0.022
    days = [break_even(gb) for gb in (1_000, 10_000, 100_000, 1_000_000)]
    assert days == sorted(days)
    assert days[0] == pytest.approx(
        1_000 * (0.02 + 0.023 * 24 / 730) / (100 + 1_000 * 0.022 / DAYS_PER_MONTH)
    )
    assert days[-1] < storage_only
    # Kept in S3 Standard, the wait costs only the delay: in proportion to the size.
    kept = [
        _by_region(_plan([DataInput("s3://my-data/", (EAST,), gb)], (WEST,), delay_per_day=100.0))[
            WEST
        ].break_even_days
        for gb in (1_000, 2_000)
    ]
    assert kept[1] == pytest.approx(2 * kept[0])


def test_a_move_starts_once_the_copy_ends() -> None:
    plan = _plan(wait_days=5.0, delay_per_day=100.0, copy_days=3.0)
    west = _by_region(plan)[WEST]
    assert (west.wait_days, west.start_days, west.waiting_usd) == (0.0, 3.0, 300.0)
    assert west.break_even_days == pytest.approx(3 + (200 + COPY) / 100)
    assert (plan.recommendation, plan.recommended_region) == ("move", OHIO)
    # Staying needs no copy.
    assert _by_region(plan)[EAST].start_days == 5.0


def _blocks(**earliest: tuple[float, Any]) -> BlockSearch:
    """A search whose earliest block per Region starts ``days`` from now for ``fee``."""
    offerings = {
        region.replace("_", "-"): {
            "region": region.replace("_", "-"),
            "start_date": (NOW + timedelta(days=days)).isoformat(),
            "upfront_fee_usd": fee,
        }
        for region, (days, fee) in earliest.items()
    }
    return BlockSearch(24, offerings, {OHIO: "Unsupported: no"})


def test_capacity_blocks_set_every_regions_wait_and_compute() -> None:
    search = _blocks(us_east_1=(10.0, 2000.0), us_west_2=(1.0, 2100.0))
    plan = _plan(block_search=search, delay_per_day=100.0)
    options = _by_region(plan)
    stay, west = options[EAST], options[WEST]
    assert (stay.compute_basis, stay.compute_usd) == (COMPUTE_CAPACITY_BLOCK, 2000.0)
    assert (stay.wait_basis, stay.wait_days, stay.total_usd) == (WAIT_CAPACITY_BLOCK, 10.0, 3000.0)
    assert stay.capacity_block == search.earliest[EAST]
    assert (west.start_days, west.waiting_usd) == (1.0, 100.0)
    assert west.total_usd == pytest.approx(200 + COPY + 2100 + 100)
    assert west.break_even_days == pytest.approx(1 + (200 + COPY + 100) / 100)
    for region in (OHIO, IRELAND):
        option = options[region]
        assert (option.compute_usd, option.wait_basis, option.start_days, option.total_usd) == (
            None,
            WAIT_UNKNOWN,
            None,
            None,
        )
        assert option.break_even == BREAK_EVEN_UNKNOWN
    assert options[OHIO].notes == (
        "EC2 searched no Capacity Blocks in us-east-2 (Unsupported: no)",
    )
    assert options[IRELAND].notes == (
        "no Capacity Block for the job in eu-west-1 in EC2's search window",
    )
    assert (plan.wait_source, plan.block_duration_hours) == ("capacity_blocks", 24)
    assert (plan.recommendation, plan.recommended_region) == ("move", WEST)
    # A block the search could not price leaves the compute unknown, not free.
    unpriced = _plan(block_search=_blocks(us_east_1=(10.0, None)), regions=())
    assert (unpriced.options[0].wait_days, unpriced.options[0].compute_usd) == (10.0, None)
    assert unpriced.options[0].notes == ("the Capacity Block in us-east-1 has no upfront fee",)


def test_without_an_instance_type_the_compute_is_left_out() -> None:
    for plan in (
        _plan(instance_type=None, wait_days=5.0, delay_per_day=100.0),
        _plan(hourly_price=None, wait_days=5.0, delay_per_day=100.0),
    ):
        options = _by_region(plan)
        assert {option.compute_basis for option in options.values()} == {COMPUTE_NOT_PRICED}
        assert options[EAST].total_usd == 500.0
        assert options[OHIO].total_usd == pytest.approx(100 + COPY)
        assert plan.recommended_region == OHIO
    assert (
        _plan(instance_type=None).notes[-1]
        == "No --instance-type: compute is taken to cost the same everywhere"
    )


def test_an_unknown_price_leaves_what_needs_it_unknown() -> None:
    no_ireland = _plan(
        hourly_price=lambda _type, region: {EAST: 50.0, WEST: 50.0, OHIO: 50.0}.get(region),
        wait_days=1.0,
    )
    ireland = _by_region(no_ireland)[IRELAND]
    assert (ireland.compute_usd, ireland.total_usd, ireland.break_even) == (
        None,
        None,
        BREAK_EVEN_UNKNOWN,
    )
    assert ireland.notes == ("the On-Demand price of p5.48xlarge in eu-west-1 is unknown",)
    no_transfer = _plan(transfer_prices=_Transfers({(EAST, OHIO): 0.01}), wait_days=1.0)
    west = _by_region(no_transfer)[WEST]
    assert (west.transfer_usd, west.moving_usd, west.total_usd, west.break_even) == (
        None,
        None,
        None,
        BREAK_EVEN_UNKNOWN,
    )
    no_copy_price = _by_region(_plan(storage_prices=_Storage(unknown_in=(WEST,)), wait_days=1.0))[
        WEST
    ]
    assert (no_copy_price.copy_storage_usd, no_copy_price.total_usd) == (None, None)
    assert _by_region(_plan(storage_prices=None, wait_days=1.0))[WEST].copy_storage_usd is None
    # The stay's compute unknown: no move can be compared with it.
    no_stay_price = _plan(
        hourly_price=lambda _type, region: None if region == EAST else 50.0, wait_days=1.0
    )
    assert {option.break_even for option in no_stay_price.options[1:]} == {BREAK_EVEN_UNKNOWN}


@pytest.mark.parametrize(
    "storage", [_Storage(unknown_in=(EAST,)), None], ids=["no-price", "no-price-list"]
)
def test_an_unknown_storage_price_leaves_the_cost_of_waiting_unknown(storage: Any) -> None:
    plan = _plan(after_job="archive", storage_prices=storage, wait_days=2.0, delay_per_day=10.0)
    assert (plan.hold_per_day_usd, plan.waiting_per_day_usd) == (None, None)
    assert {option.waiting_usd for option in plan.options} == {None}
    assert {option.break_even for option in plan.options[1:]} == {BREAK_EVEN_UNKNOWN}
    assert plan.recommendation is None


def test_moves_that_cost_less_outright_never_favour_staying() -> None:
    cheap_ireland = {**HOURLY, IRELAND: 40.0}
    for delay in (100.0, 0.0):
        plan = _plan(hourly_price=lambda _type, region: cheap_ireland[region], delay_per_day=delay)
        ireland = _by_region(plan)[IRELAND]
        assert (ireland.break_even, ireland.break_even_days) == (BREAK_EVEN_NEVER, None)


def test_a_free_move_breaks_even_at_its_own_start() -> None:
    free = {
        "transfer_prices": _Transfers({(EAST, WEST): 0.0}),
        "storage_prices": _Storage(standard=0.0),
    }
    for delay in (0.0, 25.0):
        west = _by_region(_plan(regions=(WEST,), delay_per_day=delay, **free))[WEST]
        assert (west.break_even, west.break_even_days) == (BREAK_EVEN_DAYS, 0.0)
    later = _by_region(_plan(regions=(WEST,), copy_days=2.0, **free))[WEST]
    assert (later.break_even, later.break_even_days) == (BREAK_EVEN_DAYS, 2.0)
    # Equal totals: the data stays where it is.
    tie = _plan(regions=(WEST,), wait_days=0.0, **free)
    assert (tie.recommendation, tie.recommended_region) == ("stay", EAST)


def test_with_no_region_holding_every_input_the_cheapest_move_is_named() -> None:
    evaluation = DataInput("s3://eval-data/", (WEST,), 100.0)
    plan = _plan([TOKENS, evaluation], (WEST, OHIO))
    options = _by_region(plan)
    assert list(options) == [WEST, OHIO]
    assert {option.holds_data for option in options.values()} == {False}
    assert options[WEST].gb_to_move == 10_000.0
    assert options[OHIO].gb_to_move == 10_100.0
    assert {option.break_even for option in options.values()} == {None}
    assert (plan.stay_region, plan.recommendation, plan.recommended_region) == (None, "move", OHIO)
    assert "No Region holds every input, so every option moves data" in plan.notes
    unknown = _plan([TOKENS, evaluation], (WEST, OHIO), transfer_prices=_Transfers({}))
    assert (unknown.recommendation, unknown.recommended_region) == (None, None)


def test_an_empty_input_moves_nothing_and_needs_no_copy() -> None:
    empty = DataInput(
        "s3://train-data/empty/", (EAST,), 0.0, notes=("s3://train-data/empty/: no objects found",)
    )
    west = _by_region(_plan([empty], (WEST,), storage_prices=None))[WEST]
    assert (west.gb_to_move, west.transfer_usd, west.copy_storage_usd) == (0.0, 0.0, 0.0)
    assert west.moving_usd == 0.0


def test_a_dataset_with_several_copies_stays_in_the_cheapest_of_them() -> None:
    dataset = DataInput("dataset:imagenet", (EAST, WEST), 150.0, dataset="imagenet")
    cheaper_west = {**HOURLY, WEST: 40.0}
    plan = _plan(
        [dataset], (OHIO,), hourly_price=lambda _type, region: cheaper_west[region], wait_days=1.0
    )
    assert [(option.region, option.holds_data) for option in plan.options] == [
        (EAST, True),
        (WEST, True),
        (OHIO, False),
    ]
    assert (plan.stay_region, plan.recommendation, plan.recommended_region) == (WEST, "stay", WEST)


def test_only_regions_holding_the_data_compared_says_to_name_another() -> None:
    plan = _plan(regions=(), wait_days=5.0)
    assert [option.region for option in plan.options] == [EAST]
    assert plan.notes == ("Every Region compared holds the data: name another with --region",)
    assert (plan.recommendation, plan.recommended_region) == ("stay", EAST)


def test_the_json_document_carries_every_figure() -> None:
    plan = _plan(regions=(WEST,), wait_days=5.0, delay_per_day=100.0)
    document = plan.to_dict()
    assert document["inputs"] == [TOKENS.to_dict()]
    assert {key: document[key] for key in document if key not in ("inputs", "options")} == {
        "size_gb": 10_000.0,
        "size_is_lower_bound": False,
        "instance_type": "p5.48xlarge",
        "instance_count": 2,
        "hours": 24.0,
        "after_job": "keep",
        "delay_cost_per_day_usd": 100.0,
        "hold_cost_per_day_usd": 0.0,
        "waiting_cost_per_day_usd": 100.0,
        "copy_days": 0.0,
        "wait_source": "given",
        "capacity_block_duration_hours": None,
        "stay_region": EAST,
        "recommendation": "move",
        "recommended_region": WEST,
        "notes": list(plan.notes),
    }
    assert document["options"][1] == {
        "region": WEST,
        "holds_data": False,
        "gb_to_move": 10_000.0,
        "transfer_usd": 200.0,
        "copy_storage_usd": round(COPY, 4),
        "moving_usd": round(200 + COPY, 4),
        "compute_basis": "on_demand",
        "compute_usd": 2400.0,
        "wait_basis": "now",
        "wait_days": 0.0,
        "start_days": 0.0,
        "waiting_usd": 0.0,
        "total_usd": round(2600 + COPY, 4),
        "break_even": "days",
        "break_even_days": round((200 + COPY) / 100, 3),
        "capacity_block": None,
        "notes": [],
    }
    json.dumps(document)
    blocked = _plan(regions=(), block_search=_blocks(us_east_1=(2.0, 900.0))).to_dict()
    assert blocked["options"][0]["capacity_block"]["upfront_fee_usd"] == 900.0


# ---------------------------------------------------------------------------
# The table output
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("days", "text"),
    [
        (0.0, "now"),
        (-1.0, "now"),
        (1 / 24, "1 hour"),
        (0.2, "5 hours"),
        (1.0, "1 day"),
        (2.5, "2.5 days"),
        (12.0, "12 days"),
        (1234.56, "1,234.6 days"),
    ],
)
def test_format_days(days: float, text: str) -> None:
    assert format_days(days) == text


def _recommendation(lines: list[str]) -> str:
    return next(line for line in lines if line.startswith("Recommendation:"))


def test_the_table_shows_each_option_the_break_evens_and_the_recommendation() -> None:
    lines = report_lines(_plan(wait_days=5.0, delay_per_day=100.0))
    assert lines[:4] == [
        "Input data: 10,000 GB in us-east-1 (s3://train-data/tokens/)",
        "Job: 2 x p5.48xlarge for 1 day",
        "A day of waiting costs $100.00: $100.00 of delay and $0.00 of storage "
        "(data kept in S3 Standard after the job)",
        "",
    ]
    assert lines[4].split() == [
        "REGION",
        "MOVES",
        "MOVING",
        "COMPUTE",
        "STARTS",
        "IN",
        "WAITING",
        "TOTAL",
    ]
    assert [line.split() for line in lines[5:9]] == [
        [
            "us-east-1",
            "nothing",
            "$0.00",
            "$2,400.00",
            "5",
            "days",
            "(given)",
            "$500.00",
            "$2,900.00",
        ],
        ["us-west-2", "10,000", "GB", "$207.56", "$2,400.00", "now", "$0.00", "$2,607.56"],
        ["us-east-2", "10,000", "GB", "$107.56", "$2,400.00", "now", "$0.00", "$2,507.56"],
        ["eu-west-1", "10,000", "GB", "$207.56", "$2,880.00", "now", "$0.00", "$3,087.56"],
    ]
    assert lines[9:] == [
        "",
        "Staying in us-east-1 costs no more than moving to us-west-2 if capacity in us-east-1 "
        "comes within 2.1 days.",
        "Staying in us-east-1 costs no more than moving to us-east-2 if capacity in us-east-1 "
        "comes within 1.1 days.",
        "Staying in us-east-1 costs no more than moving to eu-west-1 if capacity in us-east-1 "
        "comes within 6.9 days.",
        "Recommendation: move to us-east-2, at $2,507.56 against $2,900.00 for waiting 5 days "
        "in us-east-1.",
        "Note: Regions that do not hold the data are taken to have capacity now: check them with "
        "gco capacity check or recommend-region",
    ]


def test_the_table_says_what_is_unknown_and_each_kind_of_break_even() -> None:
    cheap_ireland = {**HOURLY, IRELAND: 40.0}
    plan = _plan(
        hourly_price=lambda _type, region: cheap_ireland[region],
        transfer_prices=_Transfers({(EAST, WEST): 0.02, (EAST, IRELAND): 0.02}),
    )
    lines = report_lines(plan)
    assert lines[5].split()[-3:] == ["unknown", "?", "?"]
    assert lines[7].split()[3] == "?"
    assert lines[10:13] == [
        "Staying in us-east-1 costs less than moving to us-west-2 however long capacity in "
        "us-east-1 takes.",
        "Staying in us-east-1 or moving to us-east-2: the break-even is unknown, since a price or "
        "a wait it needs is unknown.",
        "Moving to eu-west-1 costs less than staying in us-east-1 even if capacity in us-east-1 "
        "is there now.",
    ]
    assert lines[13] == (
        "Recommendation: none, since the wait in us-east-1 is not known; the cheapest move is "
        "to eu-west-1, at $2,127.56, starting now; the break-even waits above say how long a "
        "wait still favours staying."
    )
    free = _plan(
        regions=(WEST,),
        transfer_prices=_Transfers({(EAST, WEST): 0.0}),
        storage_prices=_Storage(standard=0.0),
    )
    assert report_lines(free)[8] == (
        "Staying in us-east-1 costs no more than moving to us-west-2 only if capacity in "
        "us-east-1 is there now."
    )


def test_without_a_recommendation_the_table_says_why_and_names_the_cheapest_move() -> None:
    blocked = _plan(
        block_search=_blocks(us_west_2=(1.0, 2100.0)), regions=(WEST,), delay_per_day=100.0
    )
    assert _recommendation(report_lines(blocked)) == (
        "Recommendation: none, since no Capacity Block for the job was found in us-east-1; the "
        "cheapest move is to us-west-2, at $2,407.56, starting in 1 day."
    )
    unpriced = _plan(
        hourly_price=lambda _type, region: None if region == EAST else 50.0,
        wait_days=2.0,
        regions=(WEST,),
    )
    assert _recommendation(report_lines(unpriced)) == (
        "Recommendation: none, since staying in us-east-1 cannot be priced; the cheapest move is "
        "to us-west-2, at $2,607.56, starting now."
    )


def test_the_table_names_the_job_the_wait_and_the_recommendation_in_every_case() -> None:
    short = _plan(regions=(), instance_type=None, hours=12.0, wait_days=0.5)
    lines = report_lines(short)
    assert lines[1] == "Job: 12 hours, compute not priced"
    assert lines[5].split()[3:6] == ["-", "12", "hours"]
    assert lines[6] == "Recommendation: stay in us-east-1, at $0.00."
    assert report_lines(_plan(regions=(), hours=1.0))[1] == "Job: 2 x p5.48xlarge for 1 hour"
    blocked = _plan(
        block_search=_blocks(us_east_1=(10.0, 2000.0), us_west_2=(1.0, 2100.0)),
        regions=(WEST,),
        copy_days=3.0,
    )
    lines = report_lines(blocked)
    assert lines[1] == "Job: 2 x p5.48xlarge for 1 day, as a 1 day Capacity Block"
    assert lines[5].split()[4:8] == ["10", "days", "(Capacity", "Block)"]
    assert "3 days (the copy)" in lines[6]
    stays = _plan(wait_days=1.0, delay_per_day=100.0, regions=(OHIO,))
    assert _recommendation(report_lines(stays)) == (
        "Recommendation: stay in us-east-1, at $2,500.00 against $2,507.56 for moving to us-east-2."
    )
    unknown = report_lines(_plan(after_job="archive", storage_prices=None))
    assert unknown[2] == (
        "A day of waiting costs an unknown amount: a storage price is unknown "
        "(data archived to S3 Glacier Deep Archive after the job)"
    )
    archive = report_lines(_plan(after_job="delete", delay_per_day=1.0))
    assert archive[2].startswith(
        "A day of waiting costs $8.56: $1.00 of delay and $7.56 of storage (data deleted"
    )
    split = _plan(
        [
            DataInput("s3://a/", (EAST,), 1.0, size_is_lower_bound=True),
            DataInput("s3://b/", (WEST,), 1.0),
        ],
        (WEST, OHIO),
    )
    split_lines = report_lines(split)
    assert (
        split_lines[0]
        == "Input data: at least 2.0 GB in several Regions, none holding all of it (s3://a/, s3://b/)"
    )
    assert (
        _recommendation(split_lines)
        == "Recommendation: us-west-2, the cheapest of the Regions compared at $2,400.02."
    )
    nothing = _plan(
        [DataInput("s3://a/", (EAST,), 1.0), DataInput("s3://b/", (WEST,), 1.0)],
        (WEST,),
        transfer_prices=_Transfers({}),
    )
    assert (
        _recommendation(report_lines(nothing))
        == "Recommendation: none, no option's total is known."
    )


# ---------------------------------------------------------------------------
# gco capacity stay-or-move
# ---------------------------------------------------------------------------


def _config(output_format: str = "table") -> Any:
    from cli.config import GCOConfig

    return GCOConfig(project_name="test-gco", default_region=EAST, output_format=output_format)


def _run(
    args: list[str],
    *,
    inputs: list[DataInput] | None = None,
    output_format: str = "table",
    discover: Any = None,
) -> tuple[Any, MagicMock, MagicMock, MagicMock, MagicMock, Any]:
    """Run the command with every AWS read patched; the deployed Regions are us-west-2 and us-east-2."""
    from click.testing import CliRunner

    from cli.commands.capacity_cmd import capacity

    checker = MagicMock()
    checker.get_on_demand_price.side_effect = lambda _type, region: HOURLY.get(region)
    config = _config(output_format)
    with (
        patch(
            "cli.commands.capacity_cmd.resolve_data_inputs", return_value=inputs or [TOKENS]
        ) as resolve,
        patch(
            "cli.commands.capacity_cmd._default_capacity_regions",
            **({"side_effect": discover} if discover else {"return_value": [WEST, OHIO]}),
        ) as regions,
        patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker) as factory,
        patch("cli.capacity.data_locality.TransferPriceList", return_value=_Transfers()),
        patch("cli.capacity.stay_or_move.StoragePriceList", return_value=_Storage()),
    ):
        result = CliRunner().invoke(capacity, ["stay-or-move", *args], obj=config)
    return result, resolve, regions, factory, checker, config


def test_the_command_prices_the_options_and_prints_the_table() -> None:
    result, resolve, regions, factory, checker, config = _run(
        [
            "--data",
            "s3://train-data/tokens/",
            "-i",
            "p5.48xlarge",
            "--instance-count",
            "2",
            "--wait-days",
            "5",
            "--delay-cost-per-day",
            "100",
        ]
    )
    assert result.exit_code == 0, result.output
    resolve.assert_called_once_with(
        ("s3://train-data/tokens/",), (), probe_region=EAST, total_size_gb=None, config=config
    )
    regions.assert_called_once_with(config)
    factory.assert_called_once_with(config)
    assert checker.get_on_demand_price.call_count == 3
    assert "Recommendation: move to us-east-2, at $2,507.56 against $2,900.00" in result.output


def test_the_command_prints_the_json_document_for_the_named_regions() -> None:
    result, _resolve, regions, factory, _checker, _cfg = _run(
        [
            "--dataset",
            "imagenet",
            "--data-size-gb",
            "10000",
            "-r",
            "eu-west-1",
            "--after-job",
            "archive",
        ],
        output_format="json",
    )
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    assert [option["region"] for option in document["options"]] == [EAST, IRELAND]
    assert (document["after_job"], document["instance_type"]) == ("archive", None)
    assert document["options"][1]["break_even"] == "days"
    regions.assert_not_called()
    # Without --instance-type nothing prices the compute, so no checker is built.
    factory.assert_not_called()


def test_the_command_reads_the_waits_from_capacity_blocks() -> None:
    from click.testing import CliRunner

    from cli.commands.capacity_cmd import capacity

    start = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    checker = MagicMock()
    checker.find_capacity_blocks.return_value = {
        "valid_instance_type": True,
        "offerings": [{"region": EAST, "start_date": start, "upfront_fee_usd": 2000.0}],
        "rejected_probes": [],
    }
    with (
        patch("cli.commands.capacity_cmd.resolve_data_inputs", return_value=[TOKENS]),
        patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=checker),
        patch("cli.capacity.data_locality.TransferPriceList", return_value=_Transfers()),
        patch("cli.capacity.stay_or_move.StoragePriceList", return_value=_Storage()),
    ):
        result = CliRunner().invoke(
            capacity,
            [
                "stay-or-move",
                "--data",
                "s3://train-data/",
                "-i",
                "p5",
                "-r",
                "us-west-2",
                "--capacity-blocks",
                "--hours",
                "30",
            ],
            obj=_config("json"),
        )
    assert result.exit_code == 0, result.output
    checker.find_capacity_blocks.assert_called_once_with(
        "p5.48xlarge", [EAST, WEST], instance_count=1, duration_hours=48
    )
    document = json.loads(result.output)
    assert document["wait_source"] == "capacity_blocks"
    assert document["options"][0]["wait_basis"] == "capacity_block"
    assert document["options"][0]["wait_days"] == pytest.approx(3.0, abs=0.01)
    checker.get_on_demand_price.assert_not_called()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "Name the job's input data with --data or --dataset"),
        (
            ["--data", "s3://my-data/", "-i", "p5", "--capacity-blocks", "--wait-days", "3"],
            "--capacity-blocks reads the waits: pass it or --wait-days, not both",
        ),
        (
            ["--data", "s3://my-data/", "--capacity-blocks"],
            "--capacity-blocks needs --instance-type",
        ),
        (["--data", "d"], "is not an S3 URI"),
        (["--data", "s3://my-data/", "-r", "mars-1"], "'mars-1' is not an AWS Region name"),
    ],
    ids=["no-data", "both-waits", "blocks-without-type", "bad-uri", "bad-region"],
)
def test_the_command_refuses_what_it_cannot_run(args: list[str], message: str) -> None:
    result, *_rest = _run(args)
    assert result.exit_code == 2
    assert message in result.output


def test_the_command_reports_what_it_could_not_read() -> None:
    unsized = DataInput("s3://locked/", (EAST,))
    result, *_rest = _run(["--data", "s3://locked/"], inputs=[unsized])
    assert result.exit_code == 1
    assert "s3://locked/: size unknown; pass --data-size-gb to give it" in result.output
    result, *_rest = _run(["--data", "s3://my-data/"], discover=RuntimeError("no stacks"))
    assert result.exit_code == 1
    assert "Failed to compare staying and moving: no stacks" in result.output
    from cli.errors import GCOError

    result, *_rest = _run(["--data", "s3://my-data/"], discover=GCOError("CloudFormation said no"))
    assert result.exit_code == 1
    assert "CloudFormation said no" in result.output
    assert "Failed to compare" not in result.output
