"""Unit tests for `cli/capacity/data_locality.py`, the input-data facts the Region ranking weighs: S3 URI parsing, a bucket's Region from the `HeadBucket` header (sent with a refusal too), a prefix's size from a bounded listing, the standard inter-Region price picked out of an AWS Price List answer and cached per Region pair, per-Region transfer costs from each input's cheapest copy, the cost basis, relative costs and reason phrases, and `--data`/`--dataset` resolution.

Every boto3 client is a fake or a ``MagicMock`` and the dataset lookups are
stubbed, so nothing reaches AWS. The Price List products mirror the shape of a
real ``GetProducts`` answer for ``AWSDataTransfer`` filtered on
``fromRegionCode``, ``toRegionCode`` and ``transferType``: it holds the
standard product (usage type ``USE1-USW2-AWS-Out-Bytes``) and a Multipath
Resilience product for the same Regions at another price.
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cli.capacity import data_locality
from cli.capacity.data_locality import (
    BASIS_GB,
    BASIS_INPUTS,
    BASIS_USD,
    DataInput,
    DataPlacement,
    RegionTransfer,
    TransferPriceList,
    bucket_region,
    format_amount,
    format_gb,
    format_usd,
    parse_s3_uri,
    plan_data_placement,
    prefix_size,
    resolve_data_inputs,
    resolve_dataset_input,
    resolve_s3_input,
    standard_transfer_price,
    transfer_costs,
)
from tests._aws import client_error

EAST = "us-east-1"
WEST = "us-west-2"
IRELAND = "eu-west-1"
GB = data_locality.BYTES_PER_GB


@pytest.fixture(autouse=True)
def _fresh_price_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no cached Price List answer."""
    monkeypatch.setattr(data_locality, "_PRICES", {})


def _product(
    usage: str,
    transfer_type: str,
    usd: str,
    *,
    source: str = EAST,
    destination: str = WEST,
    extra: dict[str, str] | None = None,
    dimensions: dict[str, dict[str, Any]] | None = None,
) -> str:
    """One ``PriceList`` entry, shaped like the Price List's answer."""
    attributes = {
        "fromLocationType": "AWS Region",
        "fromRegionCode": source,
        "toRegionCode": destination,
        "servicecode": "AWSDataTransfer",
        "usagetype": usage,
        "transferType": transfer_type,
        "operation": "",
        **(extra or {}),
    }
    dimension = {
        "unit": "GB",
        "beginRange": "0",
        "endRange": "Inf",
        "pricePerUnit": {"USD": usd},
    }
    return json.dumps(
        {
            "product": {"productFamily": "Data Transfer", "attributes": attributes, "sku": "S"},
            "serviceCode": "AWSDataTransfer",
            "terms": {
                "OnDemand": {
                    "S.T": {
                        "priceDimensions": {"S.T.R": dimension}
                        if dimensions is None
                        else dimensions
                    }
                }
            },
        }
    )


#: The answer for us-east-1 to us-west-2, InterRegion Outbound: the Multipath
#: Resilience product first, then the standard one.
_OUTBOUND = [
    _product(
        "USE1-USW2-MultipathResilience-Out-Bytes",
        "InterRegion Outbound",
        "0.0300000000",
        extra={"cross-regionDtType": "Multipath Resilience"},
    ),
    _product("USE1-USW2-AWS-Out-Bytes", "InterRegion Outbound", "0.0200000000"),
]


# ---------------------------------------------------------------------------
# The Price List
# ---------------------------------------------------------------------------


def test_the_standard_product_is_picked_over_multipath_resilience() -> None:
    assert standard_transfer_price(_OUTBOUND, EAST, WEST) == pytest.approx(0.02)


@pytest.mark.parametrize(
    "products",
    [
        pytest.param(
            [
                _product("USE1-USW2-AWS-In-Bytes", "InterRegion Inbound", "0.0000000000"),
                _product(
                    "USE1-USW2-AWS-Out-ABytes-T1",
                    "Accelerated InterRegion Outbound using edge locations within US, Europe or "
                    "Japan",
                    "0.0400000000",
                ),
            ],
            id="inbound-and-accelerated",
        ),
        pytest.param(
            [_product("USE1-USW2-AWS-Out-Bytes", "InterRegion Outbound", "0.02", source=IRELAND)],
            id="other-source",
        ),
        pytest.param(
            [_product("USE1-USW2-AWS-Out-Bytes", "InterRegion Outbound", "0.02", destination=EAST)],
            id="other-destination",
        ),
        pytest.param([], id="no-products"),
    ],
)
def test_no_standard_product_means_no_price(products: list[str]) -> None:
    assert standard_transfer_price(products, EAST, WEST) is None


def test_products_that_do_not_parse_are_skipped() -> None:
    standard = _OUTBOUND[1]
    broken = [
        "not json",
        "[]",
        json.dumps({"product": {"attributes": "text"}}),
        json.dumps({"product": {}}),
        _product(
            "USE1-USW2-AWS-Out-Bytes",
            "InterRegion Outbound",
            "free",
        ),
        _product("USE1-USW2-AWS-Out-Bytes", "InterRegion Outbound", "0.02", dimensions={}),
    ]

    assert standard_transfer_price(broken, EAST, WEST) is None
    assert standard_transfer_price([*broken, standard], EAST, WEST) == pytest.approx(0.02)
    assert standard_transfer_price([json.loads(standard)], EAST, WEST) == pytest.approx(0.02)


def test_the_first_tier_prices_the_transfer() -> None:
    tiered = _product(
        "USE1-USW2-AWS-Out-Bytes",
        "InterRegion Outbound",
        "unused",
        dimensions={
            "later": {"beginRange": "10240", "pricePerUnit": {"USD": "0.01"}},
            "first": {"beginRange": "0", "pricePerUnit": {"USD": "0.02"}},
        },
    )

    assert standard_transfer_price([tiered], EAST, WEST) == pytest.approx(0.02)


def _price_client(price_list: list[str] | None = None) -> MagicMock:
    client = MagicMock()
    client.get_products.return_value = (
        {"PriceList": price_list} if price_list is not None else {"FormatVersion": "aws_v1"}
    )
    return client


def test_a_price_is_asked_once_per_region_pair_for_the_process() -> None:
    client = _price_client(_OUTBOUND)
    first = TransferPriceList(lambda: client)

    assert first.per_gb(EAST, WEST) == pytest.approx(0.02)
    client.get_products.assert_called_once_with(
        ServiceCode="AWSDataTransfer",
        Filters=[
            {"Type": "TERM_MATCH", "Field": "fromRegionCode", "Value": EAST},
            {"Type": "TERM_MATCH", "Field": "toRegionCode", "Value": WEST},
            {"Type": "TERM_MATCH", "Field": "transferType", "Value": "InterRegion Outbound"},
        ],
        MaxResults=100,
    )

    def refuse() -> Any:
        raise AssertionError("a cached price needs no client")

    assert TransferPriceList(refuse).per_gb(EAST, WEST) == pytest.approx(0.02)
    assert first.notes == []


def test_one_client_asks_for_every_pair() -> None:
    client = _price_client(_OUTBOUND)
    factory = MagicMock(return_value=client)
    prices = TransferPriceList(factory)

    assert prices.per_gb(EAST, WEST) == pytest.approx(0.02)
    assert prices.per_gb(IRELAND, WEST) is None
    factory.assert_called_once_with()
    assert client.get_products.call_count == 2


def test_moving_within_a_region_is_free_and_asks_nothing() -> None:
    factory = MagicMock()

    assert TransferPriceList(factory).per_gb(EAST, EAST) == 0.0
    factory.assert_not_called()


def test_a_refused_price_list_is_asked_no_more() -> None:
    client = MagicMock()
    client.get_products.side_effect = client_error(
        "AccessDeniedException", message="not authorized", operation="GetProducts"
    )
    prices = TransferPriceList(lambda: client)

    assert prices.per_gb(EAST, WEST) is None
    assert prices.per_gb(IRELAND, WEST) is None
    assert client.get_products.call_count == 1
    (note,) = prices.notes
    assert note.startswith("Transfer prices are unknown: the AWS Price List could not be read (")
    assert "AccessDeniedException" in note
    # A refusal is not cached: another price list asks again.
    assert TransferPriceList(lambda: _price_client(_OUTBOUND)).per_gb(EAST, WEST) == pytest.approx(
        0.02
    )


def test_a_client_that_cannot_be_built_leaves_prices_unknown() -> None:
    def no_endpoint() -> Any:
        raise RuntimeError("no endpoint for this partition")

    prices = TransferPriceList(no_endpoint)

    assert prices.per_gb(EAST, WEST) is None
    assert prices.notes == [
        "Transfer prices are unknown: the AWS Price List could not be read "
        "(no endpoint for this partition)"
    ]


@pytest.mark.parametrize("price_list", [[], None])
def test_a_pair_without_a_price_is_noted_and_cached(price_list: list[str] | None) -> None:
    client = _price_client(price_list)
    note = "The AWS Price List has no inter-Region transfer price from us-east-1 to us-west-2"

    first = TransferPriceList(lambda: client)
    assert first.per_gb(EAST, WEST) is None
    assert first.notes == [note]

    second = TransferPriceList(lambda: client)
    assert second.per_gb(EAST, WEST) is None
    assert second.notes == [note]
    assert client.get_products.call_count == 1


def test_the_default_client_is_the_price_list_endpoint() -> None:
    with patch("cli.capacity.data_locality.boto3.client") as boto_client:
        boto_client.return_value = _price_client(_OUTBOUND)
        assert TransferPriceList().per_gb(EAST, WEST) == pytest.approx(0.02)

    boto_client.assert_called_once_with("pricing", region_name="us-east-1")


# ---------------------------------------------------------------------------
# Transfer costs
# ---------------------------------------------------------------------------

#: us-east-1 to us-west-2 costs 0.02 per GB, eu-west-1 to us-west-2 0.05.
_PRICES = {(EAST, WEST): 0.02, (IRELAND, WEST): 0.05, (WEST, EAST): 0.02, (IRELAND, EAST): 0.02}


def _price(source: str, destination: str) -> float | None:
    return 0.0 if source == destination else _PRICES.get((source, destination))


def test_a_region_that_holds_the_input_moves_nothing() -> None:
    train = DataInput("s3://train-data/set/", (EAST,), 120.0)

    costs = transfer_costs([train], [EAST, WEST], price_per_gb=_price)

    assert costs[EAST] == RegionTransfer(EAST, 0.0, False, 0.0, 0, 0, True)
    assert costs[WEST] == RegionTransfer(WEST, 120.0, False, pytest.approx(2.4), 1, 0, False)


def test_an_input_moves_from_its_cheapest_copy() -> None:
    dataset = DataInput("dataset:imagenet", (IRELAND, EAST), 100.0, dataset="imagenet")

    costs = transfer_costs([dataset], [WEST, EAST, IRELAND], price_per_gb=_price)

    assert costs[WEST].estimated_usd == pytest.approx(2.0)
    assert (costs[EAST].all_local, costs[IRELAND].all_local) == (True, True)


@pytest.mark.parametrize(
    ("inputs", "price_per_gb"),
    [
        pytest.param(
            [DataInput("s3://a-bucket", (IRELAND, "ap-south-1"), 10.0)],
            _price,
            id="one-copy-unpriced",
        ),
        pytest.param([DataInput("s3://a-bucket", (EAST,), 10.0)], None, id="no-price-list"),
    ],
)
def test_a_missing_price_leaves_the_cost_unknown(
    inputs: list[DataInput], price_per_gb: Any
) -> None:
    (row,) = transfer_costs(inputs, [WEST], price_per_gb=price_per_gb).values()

    assert (row.gb_to_move, row.estimated_usd, row.inputs_to_move) == (10.0, None, 1)


def test_an_input_of_unknown_size_still_counts_as_moving() -> None:
    asked: list[tuple[str, str]] = []

    def price(source: str, destination: str) -> float | None:
        asked.append((source, destination))
        return _price(source, destination)

    unsized = DataInput("s3://a-bucket/x", (EAST,))
    sized = DataInput("s3://b-bucket/y", (IRELAND,), 5.0, size_is_lower_bound=True)

    (row,) = transfer_costs([unsized, sized], [WEST], price_per_gb=price).values()

    assert row == RegionTransfer(WEST, 5.0, True, None, 2, 1, False)
    # The cost is unknown once a size is: no price is asked for the rest.
    assert asked == []


def test_an_input_without_a_region_moves_nowhere() -> None:
    lost = DataInput("s3://gone-bucket", notes=("s3://gone-bucket: Region unknown",))

    costs = transfer_costs([lost], [EAST, WEST], price_per_gb=_price)

    assert costs[EAST] == RegionTransfer(EAST, 0.0, False, 0.0, 0, 0, False)
    assert transfer_costs([], [EAST])[EAST].all_local is False


# ---------------------------------------------------------------------------
# What a ranking weighs
# ---------------------------------------------------------------------------


def _placement(
    inputs: list[DataInput],
    regions: tuple[str, ...] = (EAST, WEST, IRELAND),
    price_per_gb: Any = _price,
    weight: float = 0.25,
) -> DataPlacement:
    return DataPlacement(
        tuple(inputs), weight, transfer_costs(inputs, regions, price_per_gb=price_per_gb)
    )


def test_the_basis_is_cost_when_every_compared_region_has_one() -> None:
    placement = _placement([DataInput("s3://train-data", (EAST,), 100.0)])

    assert placement.basis([EAST, WEST]) == BASIS_USD
    # Nothing prices us-east-1 to eu-west-1, so comparing it falls back to GB.
    assert placement.basis([EAST, WEST, IRELAND]) == BASIS_GB


def test_the_costliest_region_is_one_and_a_local_region_zero() -> None:
    placement = _placement(
        [DataInput("s3://train-data", (EAST,), 100.0), DataInput("s3://eu-data", (IRELAND,), 50.0)],
        regions=(EAST, WEST),
    )

    assert placement.basis([EAST, WEST]) == BASIS_USD
    # us-east-1 moves 50 GB at 0.02 ($1), us-west-2 100 GB at 0.02 and 50 at 0.05 ($4.50).
    assert placement.relative_costs([EAST, WEST]) == {
        EAST: pytest.approx(1 / 4.5),
        WEST: pytest.approx(1.0),
    }


def test_unknown_prices_compare_the_regions_on_gb() -> None:
    placement = _placement([DataInput("s3://train-data", (EAST,), 120.0)], price_per_gb=None)

    assert placement.basis([EAST, WEST]) == BASIS_GB
    assert placement.relative_costs([EAST, WEST]) == {EAST: 0.0, WEST: 1.0}


def test_an_unknown_size_compares_the_regions_on_inputs() -> None:
    placement = _placement(
        [DataInput("s3://train-data", (EAST,)), DataInput("s3://eu-data", (IRELAND,), 1.0)]
    )

    assert placement.basis([EAST, WEST, IRELAND]) == BASIS_INPUTS
    assert placement.relative_costs([EAST, WEST, IRELAND]) == {
        EAST: 0.5,
        WEST: 1.0,
        IRELAND: 0.5,
    }


def test_nothing_known_or_nothing_to_move_weighs_nothing() -> None:
    lost = _placement([DataInput("s3://gone-bucket")])
    everywhere = _placement([DataInput("dataset:d", (EAST, WEST), 10.0, dataset="d")], (EAST, WEST))

    assert lost.basis([EAST, WEST]) is None
    assert lost.relative_costs([EAST, WEST]) == {EAST: 0.0, WEST: 0.0}
    assert everywhere.relative_costs([EAST, WEST]) == {EAST: 0.0, WEST: 0.0}
    assert everywhere.basis([]) is None


def test_the_region_record_and_the_summary() -> None:
    inputs = [
        DataInput("s3://train-data", (EAST,), 120.123456, notes=("a note",)),
        DataInput("s3://gone-bucket", notes=("a note", "another")),
    ]
    placement = DataPlacement(
        tuple(inputs),
        0.25,
        transfer_costs(inputs, [EAST, WEST], price_per_gb=_price),
        ("a price note",),
    )

    assert placement.region_record(WEST, 1.0, 0.25) == {
        "gb_to_move": 120.123,
        "gb_is_lower_bound": False,
        "estimated_usd": pytest.approx(2.4025),
        "inputs_to_move": 1,
        "inputs_of_unknown_size": 0,
        "all_local": False,
        "relative_cost": 1.0,
        "score": 0.25,
    }
    assert placement.region_record(EAST, 0.0, 0.0)["estimated_usd"] == 0.0
    summary = placement.summary([EAST, WEST], capacity_pick=WEST, weighed=True)
    assert summary == {
        "weighed": True,
        "weight": 0.25,
        "basis": BASIS_USD,
        "capacity_pick": WEST,
        "inputs": [
            {
                "uri": "s3://train-data",
                "dataset": None,
                "locations": [EAST],
                "size_gb": 120.123,
                "size_is_lower_bound": False,
                "notes": ["a note"],
            },
            {
                "uri": "s3://gone-bucket",
                "dataset": None,
                "locations": [],
                "size_gb": None,
                "size_is_lower_bound": False,
                "notes": ["a note", "another"],
            },
        ],
        "notes": ["a note", "another", "a price note"],
    }
    unpriced = _placement([DataInput("s3://train-data", (EAST,), 1.0)], price_per_gb=None)
    assert unpriced.region_record(WEST, 1.0, 0.25)["estimated_usd"] is None


def test_the_notes_say_when_no_input_region_is_known() -> None:
    placement = _placement([DataInput("s3://gone-bucket", notes=("gone",))])

    assert placement.notes() == ["gone", "No input's Region is known, so the data is not weighed"]


@pytest.mark.parametrize(
    ("inputs", "best", "capacity_pick", "reason"),
    [
        pytest.param(
            [DataInput("s3://train-data", (EAST,), 120.0)],
            EAST,
            EAST,
            "120 GB of input is in us-east-1",
            id="local",
        ),
        pytest.param(
            [DataInput("s3://train-data", (EAST,), 120.0)],
            EAST,
            WEST,
            "120 GB of input is in us-east-1; us-west-2 would move 120 GB for about $2.40",
            id="data-changed-the-pick",
        ),
        pytest.param(
            [DataInput("s3://train-data", (EAST,), 120.0)],
            WEST,
            WEST,
            "us-west-2 would move 120 GB of input for about $2.40",
            id="moves",
        ),
        pytest.param(
            [DataInput("s3://train-data", (EAST,), 20.0), DataInput("s3://more", (WEST,), 100.0)],
            EAST,
            WEST,
            "us-east-1 would move 100 GB of input for about $2.00; "
            "us-west-2 would move 20.0 GB for about $0.40",
            id="both-move",
        ),
        pytest.param(
            [DataInput("s3://train-data", (EAST,), 12.5, size_is_lower_bound=True)],
            EAST,
            IRELAND,
            "at least 12.5 GB of input is in us-east-1; eu-west-1 would move at least 12.5 GB",
            id="lower-bound-and-no-price",
        ),
        pytest.param(
            [DataInput("s3://train-data", (EAST,))],
            EAST,
            WEST,
            "the input is in us-east-1; us-west-2 would move 1 input of unknown size",
            id="unknown-size",
        ),
        pytest.param(
            [DataInput("s3://gone-bucket")],
            EAST,
            WEST,
            "input data location unknown, not weighed",
            id="nothing-located",
        ),
    ],
)
def test_the_reason_phrase(
    inputs: list[DataInput], best: str, capacity_pick: str, reason: str
) -> None:
    assert _placement(inputs).reason(best, capacity_pick) == reason


@pytest.mark.parametrize(
    ("gb", "text"),
    [
        (0.0, "0.0 GB"),
        (0.004, "under 0.1 GB"),
        (0.05, "0.1 GB"),
        (0.44, "0.4 GB"),
        (12.5, "12.5 GB"),
        (120.4, "120 GB"),
        (1234.5, "1,234 GB"),
    ],
)
def test_format_gb(gb: float, text: str) -> None:
    assert format_gb(gb) == text


@pytest.mark.parametrize(
    ("usd", "text"),
    [(0.0, "$0.00"), (0.004, "under $0.01"), (2.4, "$2.40"), (1234.567, "$1,234.57")],
)
def test_format_usd(usd: float, text: str) -> None:
    assert format_usd(usd) == text


@pytest.mark.parametrize(
    ("kwargs", "text"),
    [
        ({"gb": 120.0}, "120 GB"),
        ({"gb": 120.0, "lower_bound": True}, "at least 120 GB"),
        ({"gb": 0.0, "unsized": 2}, "2 inputs of unknown size"),
        ({"gb": 5.0, "unsized": 1}, "5.0 GB and 1 input of unknown size"),
    ],
)
def test_format_amount(kwargs: dict[str, Any], text: str) -> None:
    assert format_amount(**kwargs) == text


def test_a_placement_is_priced_once_from_the_price_list() -> None:
    client = _price_client(_OUTBOUND)
    inputs = [DataInput("s3://train-data", (EAST,), 100.0)]

    placement = plan_data_placement(
        inputs, [EAST, WEST], weight=0.5, prices=TransferPriceList(lambda: client)
    )

    assert placement.weight == 0.5
    assert placement.transfers[WEST].estimated_usd == pytest.approx(2.0)
    assert placement.price_notes == ()
    assert client.get_products.call_count == 1


def test_a_placement_keeps_the_price_list_notes() -> None:
    client = MagicMock()
    client.get_products.side_effect = client_error("AccessDeniedException")
    inputs = [DataInput("s3://train-data", (EAST,), 100.0)]

    placement = plan_data_placement(inputs, [EAST, WEST], prices=TransferPriceList(lambda: client))

    assert placement.weight == data_locality.DEFAULT_DATA_WEIGHT
    assert placement.basis([EAST, WEST]) == BASIS_GB
    (note,) = placement.price_notes
    assert note.startswith("Transfer prices are unknown")


def test_a_placement_without_a_price_list_compares_gb() -> None:
    placement = plan_data_placement([DataInput("s3://train-data", (EAST,), 1.0)], [EAST, WEST])

    assert placement.basis([EAST, WEST]) == BASIS_GB


def test_a_negative_weight_is_refused() -> None:
    with pytest.raises(ValueError, match=r"The data weight must be 0 or more, not -0\.1"):
        plan_data_placement([], [EAST], weight=-0.1)


# ---------------------------------------------------------------------------
# S3: where an input is and how big it is
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("uri", "parsed"),
    [
        ("s3://train-data", ("train-data", "")),
        ("s3://train-data/", ("train-data", "")),
        ("s3://train-data/set", ("train-data", "set")),
        ("s3://my.data-1/a/b/", ("my.data-1", "a/b/")),
    ],
)
def test_an_s3_uri_is_split_into_bucket_and_prefix(uri: str, parsed: tuple[str, str]) -> None:
    assert parse_s3_uri(uri) == parsed


@pytest.mark.parametrize(
    ("uri", "message"),
    [
        ("train-data/set", "is not an S3 URI"),
        ("https://train-data/set", "is not an S3 URI"),
        ("s3://", "does not name an S3 bucket"),
        ("s3://ab", "does not name an S3 bucket"),
        ("s3://Train-Data", "does not name an S3 bucket"),
        ("s3://-train/set", "does not name an S3 bucket"),
    ],
)
def test_a_malformed_uri_is_refused(uri: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_s3_uri(uri)


def _head_error(code: str, status: int, region: str | None = None) -> Exception:
    error = client_error(code, message=code, operation="HeadBucket", http_status=status)
    if region:
        error.response["ResponseMetadata"]["HTTPHeaders"] = {"x-amz-bucket-region": region}
    return error


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        pytest.param(
            {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": IRELAND}}},
            (IRELAND, None),
            id="header",
        ),
        pytest.param({"BucketRegion": WEST}, (WEST, None), id="bucket-region-field"),
        pytest.param(
            {"ResponseMetadata": {"HTTPHeaders": {}}},
            (None, "S3 did not say where bucket train-data is"),
            id="no-header",
        ),
        pytest.param(_head_error("403", 403, IRELAND), (IRELAND, None), id="refused"),
        pytest.param(_head_error("301", 301, WEST), (WEST, None), id="redirected"),
        pytest.param(
            _head_error("404", 404), (None, "bucket train-data does not exist"), id="missing"
        ),
    ],
)
def test_the_bucket_region(answer: Any, expected: tuple[str | None, str | None]) -> None:
    client = MagicMock()
    if isinstance(answer, Exception):
        client.head_bucket.side_effect = answer
    else:
        client.head_bucket.return_value = answer

    assert bucket_region(client, "train-data") == expected
    client.head_bucket.assert_called_once_with(Bucket="train-data")


def test_a_bucket_region_that_cannot_be_read_says_why() -> None:
    refused = MagicMock()
    refused.head_bucket.side_effect = _head_error("400", 400)
    broken = MagicMock()
    broken.head_bucket.side_effect = RuntimeError("no credentials")

    region, why = bucket_region(refused, "train-data")
    assert region is None
    assert why is not None and why.startswith("S3 did not say where bucket train-data is (")
    assert bucket_region(broken, "train-data") == (
        None,
        "S3 could not be asked where bucket train-data is (no credentials)",
    )


class _Bucket:
    """A fake S3 client over one bucket's keys and sizes, recording its calls."""

    def __init__(self, objects: dict[str, int], *, page_size: int = 2) -> None:
        self.objects = dict(sorted(objects.items()))
        self.page_size = page_size
        self.listed: list[str] = []
        self.pages_read = 0
        self.region = EAST

    def head_bucket(self, Bucket: str) -> dict[str, Any]:
        return {"ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": self.region}}}

    def _keys(self, prefix: str) -> list[str]:
        return [key for key in self.objects if key.startswith(prefix)]

    def get_paginator(self, name: str) -> Any:
        assert name == "list_objects_v2"
        bucket = self

        class _Pages:
            def paginate(self, Bucket: str, Prefix: str) -> Iterator[dict[str, Any]]:
                bucket.listed.append(Prefix)
                keys = bucket._keys(Prefix)
                chunks = [
                    keys[i : i + bucket.page_size] for i in range(0, len(keys), bucket.page_size)
                ]
                for index, chunk in enumerate(chunks or [[]]):
                    bucket.pages_read += 1
                    page: dict[str, Any] = {"IsTruncated": index < len(chunks) - 1}
                    if chunk:
                        page["Contents"] = [{"Key": k, "Size": bucket.objects[k]} for k in chunk]
                    yield page

        return _Pages()

    def list_objects_v2(self, Bucket: str, Prefix: str, MaxKeys: int) -> dict[str, Any]:
        self.listed.append(f"{Prefix}#1")
        keys = self._keys(Prefix)[:MaxKeys]
        if not keys:
            return {"KeyCount": 0}
        return {"Contents": [{"Key": k, "Size": self.objects[k]} for k in keys]}


def test_a_prefix_is_read_as_a_folder() -> None:
    bucket = _Bucket({"set/a": GB, "set/b": 2 * GB, "set/c": GB, "set-old/a": 99 * GB})

    size = prefix_size(bucket, "train-data", "set")

    assert (size.size_gb, size.objects, size.lower_bound, size.note) == (4.0, 3, False, None)
    assert bucket.listed == ["set/"]


def test_a_long_listing_is_a_lower_bound() -> None:
    bucket = _Bucket({f"set/{n}": GB for n in range(7)})

    size = prefix_size(bucket, "train-data", "set/", max_pages=2)

    assert (size.size_gb, size.objects, size.lower_bound) == (4.0, 4, True)
    assert size.note == "size is a lower bound: the listing stopped after 4 objects"
    assert bucket.pages_read == 2


def test_the_last_page_ends_the_listing_however_many_pages_are_allowed() -> None:
    bucket = _Bucket({"set/a": GB, "set/b": GB})

    size = prefix_size(bucket, "train-data", "set/", max_pages=1)

    assert (size.size_gb, size.lower_bound) == (2.0, False)


def test_an_object_named_by_the_uri_is_sized_when_the_folder_is_empty() -> None:
    bucket = _Bucket({"model.safetensors": 3 * GB, "model.safetensors.bak": GB})

    size = prefix_size(bucket, "train-data", "model.safetensors")

    assert (size.size_gb, size.objects, size.note) == (3.0, 1, None)
    assert bucket.listed == ["model.safetensors/", "model.safetensors#1"]


@pytest.mark.parametrize(
    ("objects", "prefix", "listed"),
    [
        ({"set-old/a": GB}, "set", ["set/", "set#1"]),
        ({}, "set", ["set/", "set#1"]),
        ({"other/a": GB}, "set/", ["set/"]),
        ({}, "", [""]),
    ],
)
def test_an_empty_prefix_is_zero_gb_and_says_so(
    objects: dict[str, int], prefix: str, listed: list[str]
) -> None:
    bucket = _Bucket(objects)

    size = prefix_size(bucket, "train-data", prefix)

    assert (size.size_gb, size.objects, size.note) == (0.0, 0, "no objects found")
    assert bucket.listed == listed


def test_a_listing_that_fails_leaves_the_size_unknown() -> None:
    client = MagicMock()
    client.get_paginator.return_value.paginate.side_effect = client_error(
        "AccessDenied", message="Access Denied", operation="ListObjectsV2"
    )

    size = prefix_size(client, "train-data", "set/")

    assert size.size_gb is None
    assert size.note is not None
    assert size.note.startswith("size unknown, the objects could not be listed (")


# ---------------------------------------------------------------------------
# --data and --dataset as inputs
# ---------------------------------------------------------------------------


def test_an_s3_input_is_located_then_listed_in_its_own_region() -> None:
    bucket = _Bucket({"set/a": 2 * GB})
    bucket.region = IRELAND
    asked: list[str] = []

    def factory(region: str) -> _Bucket:
        asked.append(region)
        return bucket

    item = resolve_s3_input("s3://train-data/set", probe_region=EAST, client_factory=factory)

    assert item == DataInput("s3://train-data/set", (IRELAND,), 2.0)
    assert asked == [EAST, IRELAND]


def test_a_given_size_skips_the_listing() -> None:
    bucket = _Bucket({"set/a": GB})

    item = resolve_s3_input(
        "s3://train-data/set", probe_region=EAST, client_factory=lambda _r: bucket, size_gb=50.0
    )

    assert item == DataInput("s3://train-data/set", (EAST,), 50.0)
    assert bucket.listed == []


def test_an_s3_input_carries_the_listing_note() -> None:
    bucket = _Bucket({f"set/{n}": GB for n in range(3)}, page_size=1)

    item = resolve_s3_input(
        "s3://train-data/set/", probe_region=EAST, client_factory=lambda _r: bucket, max_pages=2
    )

    assert (item.size_gb, item.size_is_lower_bound) == (2.0, True)
    assert item.notes == (
        "s3://train-data/set/: size is a lower bound: the listing stopped after 2 objects",
    )


def test_an_input_whose_region_is_unknown_is_not_listed() -> None:
    client = MagicMock()
    client.head_bucket.side_effect = _head_error("404", 404)

    item = resolve_s3_input(
        "s3://gone-bucket/x", probe_region=EAST, client_factory=lambda _r: client, size_gb=1.0
    )

    assert item == DataInput(
        "s3://gone-bucket/x",
        size_gb=1.0,
        notes=(
            "s3://gone-bucket/x: Region unknown, bucket gone-bucket does not exist; not weighed",
        ),
    )
    client.get_paginator.assert_not_called()


def test_a_dataset_is_every_region_with_a_complete_copy() -> None:
    copies = {
        WEST: "s3://west-bucket/datasets/imagenet/",
        EAST: "s3://east-bucket/datasets/imagenet/",
    }
    reads: list[tuple[str, str]] = []

    def read_bytes(region: str, uri: str) -> int | None:
        reads.append((region, uri))
        return None if region == EAST else 150 * GB

    item = resolve_dataset_input("imagenet", locate=lambda _n: copies, read_bytes=read_bytes)

    assert item == DataInput("dataset:imagenet", (EAST, WEST), 150.0, dataset="imagenet")
    assert reads == [(EAST, copies[EAST]), (WEST, copies[WEST])]


def test_a_dataset_size_can_be_given() -> None:
    def no_read(_region: str, _uri: str) -> int | None:
        raise AssertionError("a given size reads no manifest")

    item = resolve_dataset_input(
        "imagenet",
        locate=lambda _n: {EAST: "s3://b/datasets/imagenet/"},
        read_bytes=no_read,
        size_gb=9.0,
    )

    assert (item.locations, item.size_gb) == ((EAST,), 9.0)


@pytest.mark.parametrize(
    ("locate", "locations", "note"),
    [
        pytest.param(
            lambda _n: {},
            (),
            "dataset:imagenet: no Region has a complete copy; not weighed",
            id="no-copy",
        ),
        pytest.param(
            lambda _n: {EAST: "s3://b/datasets/imagenet/"},
            (EAST,),
            "dataset:imagenet: size unknown, no copy's manifest could be read",
            id="no-manifest",
        ),
    ],
)
def test_a_dataset_says_what_it_could_not_read(
    locate: Any, locations: tuple[str, ...], note: str
) -> None:
    item = resolve_dataset_input("imagenet", locate=locate, read_bytes=lambda _r, _u: None)

    assert (item.locations, item.size_gb, item.notes) == (locations, None, (note,))


def test_a_dataset_lookup_that_fails_is_not_weighed() -> None:
    def broken(_name: str) -> dict[str, str]:
        raise RuntimeError("no deployment configured")

    item = resolve_dataset_input("imagenet", locate=broken, read_bytes=lambda _r, _u: None)

    assert item.locations == ()
    assert item.notes == (
        "dataset:imagenet: its copies could not be looked up (no deployment configured); "
        "not weighed",
    )


def _manifest_client(body: bytes | Exception) -> MagicMock:
    client = MagicMock()
    if isinstance(body, Exception):
        client.get_object.side_effect = body
    else:
        client.get_object.return_value = {"Body": io.BytesIO(body)}
    return client


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(json.dumps({"total_bytes": 3 * GB}).encode(), 3 * GB, id="manifest"),
        pytest.param(json.dumps({"total_bytes": "3"}).encode(), None, id="not-a-count"),
        pytest.param(json.dumps({"total_bytes": True}).encode(), None, id="a-bool"),
        pytest.param(client_error("NoSuchKey", operation="GetObject"), None, id="no-manifest"),
        pytest.param(client_error("AccessDenied", operation="GetObject"), None, id="refused"),
    ],
)
def test_the_dataset_size_comes_from_a_copys_manifest(
    body: bytes | Exception, expected: int | None
) -> None:
    client = _manifest_client(body)

    with patch("cli.datasets.create_s3_client", return_value=client) as create:
        size = data_locality._manifest_bytes(WEST, "s3://west-bucket/datasets/imagenet/")

    assert size == expected
    create.assert_called_once_with(WEST)
    client.get_object.assert_called_once_with(
        Bucket="west-bucket", Key="datasets/imagenet/.gco-dataset.json"
    )


def test_the_dataset_locations_come_from_gco_datasets() -> None:
    config = object()
    with patch("cli.datasets.dataset_locations", return_value={EAST: "s3://b/"}) as locate:
        assert data_locality._dataset_locations("imagenet", config) == {EAST: "s3://b/"}

    locate.assert_called_once_with("imagenet", config=config)


def test_the_inputs_are_resolved_with_one_client_per_region() -> None:
    bucket = _Bucket({"set/a": GB})
    made: list[str] = []

    def factory(region: str) -> _Bucket:
        made.append(region)
        return bucket

    inputs = resolve_data_inputs(
        ["s3://train-data/set", "s3://more-data/set"],
        ["imagenet"],
        probe_region=EAST,
        s3_client_factory=factory,
        locate_dataset=lambda _n: {WEST: "s3://w/datasets/imagenet/"},
        dataset_bytes=lambda _r, _u: 2 * GB,
    )

    assert [(item.uri, item.locations, item.size_gb) for item in inputs] == [
        ("s3://train-data/set", (EAST,), 1.0),
        ("s3://more-data/set", (EAST,), 1.0),
        ("dataset:imagenet", (WEST,), 2.0),
    ]
    assert made == [EAST]


def test_a_total_size_is_split_evenly_between_the_inputs() -> None:
    bucket = _Bucket({})

    inputs = resolve_data_inputs(
        ["s3://train-data/set"],
        ["imagenet"],
        probe_region=EAST,
        total_size_gb=300.0,
        s3_client_factory=lambda _r: bucket,
        locate_dataset=lambda _n: {WEST: "s3://w/datasets/imagenet/"},
    )

    assert [item.size_gb for item in inputs] == [150.0, 150.0]
    assert inputs[0].notes == ("s3://train-data/set: counted as 150 GB of the 300 GB given",)
    assert inputs[1].notes == ("dataset:imagenet: counted as 150 GB of the 300 GB given",)
    assert bucket.listed == []


def test_a_client_that_cannot_be_built_leaves_the_input_unlocated() -> None:
    def no_client(_region: str) -> Any:
        raise RuntimeError("unknown endpoint")

    (item,) = resolve_data_inputs(
        ["s3://train-data/set"], probe_region=EAST, s3_client_factory=no_client
    )

    assert item == DataInput(
        "s3://train-data/set",
        notes=("s3://train-data/set: S3 could not be asked (unknown endpoint); not weighed",),
    )
    with pytest.raises(ValueError, match="is not an S3 URI"):
        resolve_data_inputs(["train-data/set"], probe_region=EAST, s3_client_factory=no_client)


def test_one_input_takes_the_whole_given_size() -> None:
    (item,) = resolve_data_inputs(
        ["s3://train-data"],
        probe_region=EAST,
        total_size_gb=10.0,
        s3_client_factory=lambda _r: _Bucket({}),
    )

    assert (item.size_gb, item.notes) == (10.0, ())
    assert resolve_data_inputs(probe_region=EAST, total_size_gb=10.0) == []


def test_the_default_readers_are_boto3_and_gco_datasets() -> None:
    bucket = _Bucket({"set/a": GB})
    config = object()
    with (
        patch("cli.capacity.data_locality.boto3.client", return_value=bucket) as boto_client,
        patch("cli.datasets.dataset_locations", return_value={}) as locate,
    ):
        inputs = resolve_data_inputs(
            ["s3://train-data/set"], ["imagenet"], probe_region=WEST, config=config
        )

    boto_client.assert_any_call("s3", region_name=WEST)
    locate.assert_called_once_with("imagenet", config=config)
    assert [item.locations for item in inputs] == [(EAST,), ()]
