"""Data-aware Region placement: how `--data` and `--dataset` change the EKS Region ranking in `cli/capacity/multi_region.py`, report each Region's transfer numbers and reason, leave the HyperPod and PCS rankings' order alone, and reach `gco capacity recommend-region`, `gco jobs submit-sqs --auto-region` and the MCP `recommend_region` tool.

The checker's capacity reads and the Price List are fakes; nothing reaches
AWS. Without data, every ranking returns exactly what it did before: the data
term is added only when inputs are given, and a Region keeps its place behind
Regions with more complete telemetry whatever its data.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cli.capacity import data_locality
from cli.capacity.data_locality import DataInput
from cli.capacity.multi_region import (
    DEFAULT_SIGNAL_WEIGHTS,
    SIMPLE_POINTS_PER_WEIGHT,
    MultiRegionCapacityChecker,
    RegionCapacity,
    compute_weighted_score,
)
from tests._aws import client_error

EAST = "us-east-1"
WEST = "us-west-2"
IRELAND = "eu-west-1"
TRAIN = DataInput("s3://train-data/set/", (EAST,), 120.0)


@pytest.fixture(autouse=True)
def _fresh_price_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(data_locality, "_PRICES", {})


def _standard_product(source: str, destination: str, usd: float) -> str:
    return json.dumps(
        {
            "product": {
                "attributes": {
                    "fromRegionCode": source,
                    "toRegionCode": destination,
                    "transferType": "InterRegion Outbound",
                    "usagetype": "X-Y-AWS-Out-Bytes",
                }
            },
            "terms": {
                "OnDemand": {
                    "t": {
                        "priceDimensions": {
                            "d": {"beginRange": "0", "pricePerUnit": {"USD": str(usd)}}
                        }
                    }
                }
            },
        }
    )


class _PriceList:
    """A ``pricing`` client answering ``GetProducts`` from a table of prices."""

    def __init__(self, prices: dict[tuple[str, str], float] | None = None, *, refuse: bool = False):
        self.prices = prices or {}
        self.refuse = refuse
        self.asked: list[tuple[str, str]] = []

    def get_products(self, ServiceCode: str, Filters: list[dict[str, str]], MaxResults: int) -> Any:
        assert ServiceCode == "AWSDataTransfer"
        values = {item["Field"]: item["Value"] for item in Filters}
        pair = (values["fromRegionCode"], values["toRegionCode"])
        self.asked.append(pair)
        if self.refuse:
            raise client_error(
                "AccessDeniedException", message="not authorized", operation="GetProducts"
            )
        if pair not in self.prices:
            return {"PriceList": []}
        return {"PriceList": [_standard_product(*pair, self.prices[pair])]}


#: Inter-Region prices between the test Regions, 0.02 per GB each way.
_PRICES = {(a, b): 0.02 for a in (EAST, WEST, IRELAND) for b in (EAST, WEST, IRELAND) if a != b}


def _checker(
    capacities: list[RegionCapacity], prices: _PriceList | None = None
) -> tuple[MultiRegionCapacityChecker, _PriceList]:
    checker = object.__new__(MultiRegionCapacityChecker)
    checker.config = SimpleNamespace(default_region=EAST)
    checker._last_region_errors = []
    price_list = prices or _PriceList(_PRICES)
    checker._session = MagicMock()
    checker._session.client.side_effect = lambda service, **_kwargs: {"pricing": price_list}[
        service
    ]
    checker.get_all_regions_capacity = MagicMock(return_value=capacities)
    return checker, price_list


def _capacity(
    region: str, *, queue: int = 0, gpu: float = 0.0, jobs: int = 0, missing: tuple[str, ...] = ()
) -> RegionCapacity:
    """A Region with complete telemetry (or the ``missing`` signals) and its simple score."""
    capacity = RegionCapacity(
        region=region,
        queue_depth=queue,
        gpu_utilization=gpu,
        running_jobs=jobs,
        total_gpus=8,
        available_gpus=8,
        telemetry_status="partial" if missing else "complete",
        unavailable_signals=list(missing),
    )
    scored_missing = len({"queue", "gpu", "jobs"}.intersection(missing))
    capacity.recommendation_score = queue * 10 + gpu + jobs * 5 + scored_missing * 1000.0
    return capacity


def test_the_simple_ranking_converts_the_weight_at_the_gpu_rate() -> None:
    assert DEFAULT_SIGNAL_WEIGHTS["gpu_utilization"] == 0.15
    assert round(SIMPLE_POINTS_PER_WEIGHT, 4) == 666.6667
    # Busy GPUs cost 0.15 on the weighted scale, all other signals at their best.
    busy = compute_weighted_score(1.0, 0.0, 0, 100.0, 0, 1.0)
    idle = compute_weighted_score(1.0, 0.0, 0, 0.0, 0, 1.0)
    assert busy - idle == pytest.approx(DEFAULT_SIGNAL_WEIGHTS["gpu_utilization"])


def test_without_data_every_ranking_is_what_it_was() -> None:
    capacities = [_capacity(WEST), _capacity(EAST, gpu=30.0)]
    checker, prices = _checker(capacities)

    plain = checker.recommend_region_for_job()

    assert checker.recommend_region_for_job(data=None) == plain
    assert checker.recommend_region_for_job(data=[]) == plain
    assert "data_locality" not in plain
    assert [entry["region"] for entry in plain["all_regions"]] == [WEST, EAST]
    assert all("capacity_score" not in entry for entry in plain["all_regions"])
    assert prices.asked == []


# ---------------------------------------------------------------------------
# The simple ranking (no instance type)
# ---------------------------------------------------------------------------


def test_data_moves_the_simple_pick_next_to_it() -> None:
    # us-west-2 is idle; us-east-1 is 30 points busy but holds the 120 GB.
    checker, prices = _checker([_capacity(WEST), _capacity(EAST, gpu=30.0)])

    result = checker.recommend_region_for_job(data=[TRAIN])

    assert result["region"] == EAST
    assert result["reason"].startswith(
        "120 GB of input is in us-east-1; us-west-2 would move 120 GB for about $2.40, "
    )
    assert result["score"] == 30.0
    east, west = result["all_regions"]
    assert (east["region"], east["capacity_score"], east["score"]) == (EAST, 30.0, 30.0)
    assert east["data_locality"] == {
        "gb_to_move": 0.0,
        "gb_is_lower_bound": False,
        "estimated_usd": 0.0,
        "inputs_to_move": 0,
        "inputs_of_unknown_size": 0,
        "all_local": True,
        "relative_cost": 0.0,
        "score": 0.0,
    }
    # 0.25 of the weighted scale is 166.67 load points.
    assert (west["region"], west["capacity_score"], west["score"]) == (WEST, 0.0, 166.6667)
    assert west["data_locality"]["estimated_usd"] == pytest.approx(2.4)
    assert west["data_locality"]["relative_cost"] == 1.0
    summary = result["data_locality"]
    assert (summary["weighed"], summary["weight"], summary["basis"], summary["capacity_pick"]) == (
        True,
        0.25,
        "usd",
        WEST,
    )
    assert summary["inputs"] == [TRAIN.to_dict()]
    assert summary["notes"] == []
    assert prices.asked == [(EAST, WEST)]
    assert checker._session.client.call_args.args == ("pricing",)
    assert checker._session.client.call_args.kwargs == {"region_name": "us-east-1"}


def test_enough_spare_capacity_outweighs_the_data() -> None:
    # 200 points (a 10-job queue and busy GPUs) is more than the 166.67 the data adds.
    checker, _ = _checker([_capacity(WEST), _capacity(EAST, queue=10, gpu=100.0)])

    result = checker.recommend_region_for_job(data=[TRAIN])

    assert result["region"] == WEST
    assert result["reason"].endswith(", us-west-2 would move 120 GB of input for about $2.40")
    assert result["data_locality"]["capacity_pick"] == WEST


def test_a_weight_of_zero_reports_the_data_and_keeps_the_order() -> None:
    checker, _ = _checker([_capacity(WEST), _capacity(EAST, gpu=30.0)])

    result = checker.recommend_region_for_job(data=[TRAIN], data_weight=0)

    assert [entry["region"] for entry in result["all_regions"]] == [WEST, EAST]
    assert [entry["data_locality"]["score"] for entry in result["all_regions"]] == [0.0, 0.0]
    assert result["all_regions"][0]["data_locality"]["relative_cost"] == 1.0
    assert result["data_locality"]["weight"] == 0


def test_missing_telemetry_still_ranks_behind_whatever_the_data() -> None:
    checker, _ = _checker([_capacity(WEST), _capacity(EAST, missing=("jobs",))])

    result = checker.recommend_region_for_job(data=[TRAIN])

    assert [entry["region"] for entry in result["all_regions"]] == [WEST, EAST]


def test_with_no_telemetry_anywhere_the_data_decides_before_the_default_region() -> None:
    blind = ("queue", "gpu", "cpu", "jobs")
    capacities = [_capacity(EAST, missing=blind), _capacity(WEST, missing=blind)]
    for capacity in capacities:
        capacity.telemetry_status = "unavailable"
    checker, _ = _checker(capacities)

    held_in_west = DataInput("s3://west-data", (WEST,), 10.0)
    assert checker.recommend_region_for_job()["region"] == EAST
    assert checker.recommend_region_for_job(data=[held_in_west])["region"] == WEST
    # Data in neither Region weighs both alike: the default Region stays first.
    held_elsewhere = DataInput("s3://eu-data", (IRELAND,), 10.0)
    assert checker.recommend_region_for_job(data=[held_elsewhere])["region"] == EAST


def test_without_prices_the_regions_are_compared_on_gb() -> None:
    checker, prices = _checker(
        [_capacity(WEST), _capacity(EAST, gpu=30.0)], _PriceList(refuse=True)
    )

    result = checker.recommend_region_for_job(data=[TRAIN])

    assert result["region"] == EAST
    assert result["reason"].startswith(
        "120 GB of input is in us-east-1; us-west-2 would move 120 GB, "
    )
    assert result["data_locality"]["basis"] == "gb"
    (note,) = result["data_locality"]["notes"]
    assert note.startswith("Transfer prices are unknown: the AWS Price List could not be read (")
    assert result["all_regions"][1]["data_locality"]["estimated_usd"] is None
    assert prices.asked == [(EAST, WEST)]


def test_an_input_without_a_region_is_not_weighed_and_says_so() -> None:
    lost = DataInput(
        "s3://gone-bucket",
        notes=("s3://gone-bucket: Region unknown, bucket gone-bucket does not exist; not weighed",),
    )
    checker, prices = _checker([_capacity(WEST), _capacity(EAST, gpu=30.0)])

    result = checker.recommend_region_for_job(data=[lost])

    assert result["region"] == WEST
    assert result["reason"].endswith(", input data location unknown, not weighed")
    assert result["data_locality"]["basis"] is None
    assert result["data_locality"]["notes"] == [
        "s3://gone-bucket: Region unknown, bucket gone-bucket does not exist; not weighed",
        "No input's Region is known, so the data is not weighed",
    ]
    assert prices.asked == []


@pytest.mark.parametrize(
    ("errors", "reason"),
    [
        ([], "No capacity data available, using default region"),
        (["us-east-1: boom"], "Capacity checks failed for all regions: us-east-1: boom"),
    ],
)
def test_no_capacity_reports_the_data_unweighed(errors: list[str], reason: str) -> None:
    checker, prices = _checker([])
    checker._last_region_errors = errors

    result = checker.recommend_region_for_job(data=[TRAIN])

    assert (result["region"], result["reason"]) == (EAST, reason)
    summary = result["data_locality"]
    assert (summary["weighed"], summary["basis"], summary["capacity_pick"]) == (False, None, None)
    assert prices.asked == []
    assert "data_locality" not in checker.recommend_region_for_job()


def test_a_negative_data_weight_is_refused() -> None:
    checker, _ = _checker([_capacity(WEST)])

    with pytest.raises(ValueError, match="data_weight must be 0 or more"):
        checker.recommend_region_for_job(data=[TRAIN], data_weight=-1)


# ---------------------------------------------------------------------------
# The weighted ranking (an instance type)
# ---------------------------------------------------------------------------


def _weighted(
    checker: MultiRegionCapacityChecker,
    spot: dict[str, int],
    offered: dict[str, bool],
    **kwargs: Any,
) -> dict[str, Any]:
    with patch("cli.capacity.multi_region.CapacityChecker") as checker_class:
        market = checker_class.return_value
        market.check_instance_available_in_region.side_effect = lambda _t, region: offered[region]
        market.gpus_per_instance.return_value = 1
        market.get_spot_placement_score.side_effect = lambda _t, region, target_capacity: {
            "regional": spot[region]
        }
        market.get_spot_price_history.return_value = []
        market.get_on_demand_price.return_value = None
        market.get_capacity_block_trend.return_value = 0.0
        return checker.recommend_region_for_job(instance_type="g5.xlarge", **kwargs)


def test_data_moves_the_weighted_pick_next_to_it() -> None:
    # us-west-2 has the better Spot placement score (0.275 against 0.375) but
    # moving the 120 GB there adds the full 0.25.
    checker, _ = _checker([_capacity(WEST), _capacity(EAST)])
    spot = {WEST: 9, EAST: 5}
    offered = {WEST: True, EAST: True}

    plain = _weighted(checker, spot, offered)
    result = _weighted(checker, spot, offered, data=[TRAIN])

    assert plain["region"] == WEST
    assert "data_locality" not in plain
    assert result["region"] == EAST
    assert result["reason"] == (
        "120 GB of input is in us-east-1; us-west-2 would move 120 GB for about $2.40, "
        "moderate spot availability (50%), empty queue, 100% GPU available, no running jobs"
    )
    assert result["score"] == 0.375
    east, west = result["all_regions"]
    assert (east["region"], east["capacity_score"], east["score"]) == (EAST, 0.375, 0.375)
    assert (west["region"], west["capacity_score"], west["score"]) == (WEST, 0.275, 0.525)
    assert west["data_locality"]["score"] == 0.25
    assert result["data_locality"]["capacity_pick"] == WEST
    assert result["data_locality"]["weighed"] is True


def test_only_regions_that_offer_the_type_are_compared() -> None:
    # The data is in eu-west-1, which does not offer the type: the two Regions
    # that do both move it, so they keep their capacity order.
    checker, _ = _checker([_capacity(WEST), _capacity(EAST), _capacity(IRELAND)])
    elsewhere = DataInput("s3://eu-data", (IRELAND,), 50.0)

    result = _weighted(
        checker,
        {WEST: 9, EAST: 5, IRELAND: 9},
        {WEST: True, EAST: True, IRELAND: False},
        data=[elsewhere],
    )

    assert [entry["region"] for entry in result["all_regions"]] == [WEST, EAST]
    assert [entry["data_locality"]["relative_cost"] for entry in result["all_regions"]] == [
        1.0,
        1.0,
    ]
    assert result["reason"].endswith(", us-west-2 would move 50.0 GB of input for about $1.00")
    assert result["ineligible_regions"] == [
        {"region": IRELAND, "reason": "g5.xlarge is not offered in eu-west-1"}
    ]


# ---------------------------------------------------------------------------
# HyperPod and PCS keep their own order
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["hyperpod", "pcs"])
def test_a_backend_ranking_reports_the_data_without_reordering(backend: str) -> None:
    checker, _ = _checker([_capacity(WEST), _capacity(EAST)])
    ranking = {
        "region": WEST,
        "reason": "cluster healthy",
        "score": 0.0,
        "backend": backend,
        "all_regions": [{"region": WEST, "score": 0.0}, {"region": EAST, "score": 10.0}],
        "ineligible_regions": [],
    }
    method = f"_{backend}_recommend"

    with patch.object(
        MultiRegionCapacityChecker, method, side_effect=lambda *_a, **_k: copy.deepcopy(ranking)
    ):
        plain = checker.recommend_region_for_job(backend=backend)
        result = checker.recommend_region_for_job(backend=backend, data=[TRAIN])

    assert plain == ranking
    assert [entry["region"] for entry in result["all_regions"]] == [WEST, EAST]
    assert [entry["score"] for entry in result["all_regions"]] == [0.0, 10.0]
    west, east = result["all_regions"]
    assert (west["data_locality"]["gb_to_move"], west["data_locality"]["score"]) == (120.0, 0.0)
    assert east["data_locality"]["all_local"] is True
    assert (
        result["reason"] == "cluster healthy, us-west-2 would move 120 GB of input for about $2.40"
    )
    summary = result["data_locality"]
    assert (summary["weighed"], summary["capacity_pick"], summary["basis"]) == (False, WEST, "usd")
    assert summary["notes"] == [
        f"The {backend} ranking does not weigh input data: the numbers are for reference and "
        "the order is the ranking's own"
    ]


# ---------------------------------------------------------------------------
# gco capacity recommend-region
# ---------------------------------------------------------------------------


def _record(**numbers: Any) -> dict[str, Any]:
    record = {
        "gb_to_move": 0.0,
        "gb_is_lower_bound": False,
        "estimated_usd": 0.0,
        "inputs_to_move": 0,
        "inputs_of_unknown_size": 0,
        "all_local": True,
        "relative_cost": 0.0,
        "score": 0.0,
    }
    return record | numbers


def _recommendation(summary: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "region": EAST,
        "reason": "120 GB of input is in us-east-1; us-west-2 would move 120 GB for about $2.40",
        "score": 30.0,
        "all_regions": [
            {
                "region": EAST,
                "score": 30.0,
                "queue_depth": 0,
                "gpu_utilization": 30.0,
                "data_locality": _record(),
            },
            {
                "region": WEST,
                "score": 166.6667,
                "queue_depth": 0,
                "gpu_utilization": 0.0,
                "data_locality": _record(
                    gb_to_move=120.0,
                    estimated_usd=2.4,
                    inputs_to_move=1,
                    all_local=False,
                    relative_cost=1.0,
                ),
            },
        ],
        "data_locality": summary
        or {
            "weighed": True,
            "weight": 0.5,
            "basis": "usd",
            "capacity_pick": WEST,
            "inputs": [TRAIN.to_dict()],
            "notes": ["dataset:imagenet: no Region has a complete copy; not weighed"],
        },
    }


def _config(output_format: str = "table") -> Any:
    from cli.config import GCOConfig

    return GCOConfig(project_name="test-gco", default_region=EAST, output_format=output_format)


def _recommend(args: list[str], recommendation: dict[str, Any], output_format: str = "table"):
    from click.testing import CliRunner

    from cli.commands.capacity_cmd import capacity

    checker = MagicMock()
    checker.recommend_region_for_job.return_value = recommendation
    config = _config(output_format)
    with (
        patch("cli.capacity.get_multi_region_capacity_checker", return_value=checker),
        patch("cli.commands.capacity_cmd.resolve_data_inputs", return_value=[TRAIN]) as resolve,
    ):
        result = CliRunner().invoke(capacity, ["recommend-region", *args], obj=config)
    return result, checker, resolve, config


def test_recommend_region_weighs_the_data_and_shows_its_columns() -> None:
    result, checker, resolve, config = _recommend(
        [
            "--data",
            "s3://train-data/set/",
            "--data",
            "s3://train-data/set/",
            "--dataset",
            "imagenet",
            "--data-size-gb",
            "50",
            "--data-weight",
            "0.5",
        ],
        _recommendation(),
    )

    assert result.exit_code == 0, result.output
    resolve.assert_called_once_with(
        ("s3://train-data/set/",),
        ("imagenet",),
        probe_region=EAST,
        total_size_gb=50.0,
        config=config,
    )
    checker.recommend_region_for_job.assert_called_once_with(
        gpu_required=False,
        min_gpus=0,
        instance_type=None,
        gpu_count=0,
        backend="eks",
        data=[TRAIN],
        data_weight=0.5,
    )
    lines = result.output.splitlines()
    assert "Input data (weight 0.5, compared on estimated transfer cost)" in lines
    assert f"  {'REGION':<15} {'TO MOVE':<36} EST. COST" in lines
    assert f"  {EAST:<15} {'nothing':<36} $0.00" in lines
    assert f"  {WEST:<15} {'120 GB':<36} $2.40" in lines
    assert "  Note: dataset:imagenet: no Region has a complete copy; not weighed" in lines


def test_recommend_region_without_data_shows_no_data_columns() -> None:
    plain = _recommendation()
    del plain["data_locality"]

    result, checker, resolve, _ = _recommend([], plain)

    assert result.exit_code == 0, result.output
    assert "Input data" not in result.output
    resolve.assert_not_called()
    assert "data" not in checker.recommend_region_for_job.call_args.kwargs


def test_recommend_region_json_carries_the_numbers() -> None:
    result, _, _, _ = _recommend(["--data", "s3://train-data/set/"], _recommendation(), "json")

    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    assert document["data_locality"]["basis"] == "usd"
    assert document["all_regions"][1]["data_locality"]["estimated_usd"] == 2.4
    assert "Input data" not in result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--data", "train-data/set"], "is not an S3 URI"),
        (["--data", "s3://Bad_Bucket/x"], "does not name an S3 bucket"),
        (["--dataset", "Not A Name"], "is not a dataset name"),
        (["--data-size-gb", "5"], "--data-size-gb is the size of the --data and --dataset inputs"),
        (["--data", "s3://train-data", "--data-size-gb", "0"], "--data-size-gb"),
        (["--data", "s3://train-data", "--data-weight", "-1"], "--data-weight"),
    ],
)
def test_recommend_region_refuses_bad_data_options(args: list[str], message: str) -> None:
    result, checker, _, _ = _recommend(args, _recommendation())

    assert result.exit_code == 2, result.output
    assert message in result.output
    checker.recommend_region_for_job.assert_not_called()


def test_the_data_columns_of_an_unweighed_or_unlocated_ranking() -> None:
    from cli.commands.capacity_cmd import data_locality_lines

    backend = _recommendation({"weighed": False, "weight": 0.25, "basis": "gb", "notes": []})
    unsized = _record(
        gb_to_move=12.5,
        gb_is_lower_bound=True,
        estimated_usd=None,
        inputs_to_move=2,
        inputs_of_unknown_size=1,
        all_local=False,
    )
    backend["all_regions"][1]["data_locality"] = unsized
    lines = data_locality_lines(backend)
    assert lines[0] == "Input data (for reference: this ranking does not weigh it)"
    assert f"  {WEST:<15} {'at least 12.5 GB and 1 input of unknown size':<36} -" in lines

    lost = {"data_locality": {"weighed": True, "weight": 0.25, "basis": None, "notes": ["n"]}}
    assert data_locality_lines(lost) == [
        "Input data (not weighed: no input's Region is known)",
        "  Note: n",
    ]
    assert data_locality_lines({"region": EAST}) == []


def test_data_inputs_resolve_nothing_without_data_options() -> None:
    from cli.commands.capacity_cmd import data_inputs

    with patch("cli.commands.capacity_cmd.resolve_data_inputs") as resolve:
        assert data_inputs(_config(), (), (), None) == []

    resolve.assert_not_called()


# ---------------------------------------------------------------------------
# gco jobs submit-sqs --auto-region
# ---------------------------------------------------------------------------


@pytest.fixture
def manifest_path(tmp_path: Any) -> str:
    path = tmp_path / "job.yaml"
    path.write_text("apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: trainer\n")
    return str(path)


def _submit(args: list[str], recommendation: dict[str, Any] | None = None):
    from click.testing import CliRunner

    from cli.commands.jobs_cmd import jobs

    manager = MagicMock()
    manager.load_manifests.return_value = [{"apiVersion": "batch/v1", "kind": "Job"}]
    manager.submit_job_sqs.return_value = {"message_id": "m-1"}
    checker = MagicMock()
    checker.recommend_region_for_job.return_value = recommendation or {
        "region": EAST,
        "reason": "120 GB of input is in us-east-1",
        "data_locality": {"notes": ["s3://more-data: size unknown"]},
    }
    with (
        patch("cli.commands.jobs_cmd.get_job_manager", return_value=manager),
        patch("cli.capacity.get_capacity_checker", return_value=checker),
        patch("cli.commands.capacity_cmd.resolve_data_inputs", return_value=[TRAIN]) as resolve,
    ):
        result = CliRunner().invoke(jobs, ["submit-sqs", *args], obj=_config())
    return result, checker, resolve, manager


def test_submit_sqs_weighs_the_data_when_it_picks_the_region(manifest_path: str) -> None:
    result, checker, resolve, manager = _submit(
        [manifest_path, "--auto-region", "--data", "s3://train-data/set/", "--dataset", "imagenet"]
    )

    assert result.exit_code == 0, result.output
    resolve.assert_called_once()
    assert resolve.call_args.args == (("s3://train-data/set/",), ("imagenet",))
    checker.recommend_region_for_job.assert_called_once_with(
        gpu_required=False, gpu_count=0, backend="eks", data=[TRAIN]
    )
    assert manager.submit_job_sqs.call_args.kwargs["region"] == EAST
    assert "Selected region: us-east-1 (120 GB of input is in us-east-1)" in result.output
    assert "Input data: s3://more-data: size unknown" in result.output


def test_submit_sqs_without_data_asks_as_before(manifest_path: str) -> None:
    result, checker, resolve, _ = _submit(
        [manifest_path, "--auto-region"], {"region": WEST, "reason": "empty queue"}
    )

    assert result.exit_code == 0, result.output
    resolve.assert_not_called()
    checker.recommend_region_for_job.assert_called_once_with(
        gpu_required=False, gpu_count=0, backend="eks"
    )
    assert "Input data" not in result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--data", "s3://train-data"], "add --auto-region"),
        (["--dataset", "imagenet", "-r", EAST], "add --auto-region"),
        (["--data-size-gb", "5"], "add --auto-region"),
        (["--auto-region", "--data-size-gb", "5"], "--data-size-gb is the size of"),
    ],
)
def test_submit_sqs_refuses_data_it_would_not_weigh(
    manifest_path: str, args: list[str], message: str
) -> None:
    result, checker, _, manager = _submit([manifest_path, *args])

    assert result.exit_code == 2, result.output
    assert message in result.output
    checker.recommend_region_for_job.assert_not_called()
    manager.submit_job_sqs.assert_not_called()


# ---------------------------------------------------------------------------
# The MCP recommend_region tool
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "argv"),
    [
        pytest.param(
            {"data": "s3://train-data/set/", "datasets": "imagenet, coco", "data_size_gb": 12.5},
            [
                "--data",
                "s3://train-data/set/",
                "--dataset",
                "imagenet",
                "--dataset",
                "coco",
                "--data-size-gb",
                "12.5",
            ],
            id="one-uri",
        ),
        pytest.param(
            {"data": ["s3://train-data/a b/", "s3://more-data"], "datasets": ["imagenet"]},
            ["--data", "s3://train-data/a b/", "--data", "s3://more-data", "--dataset", "imagenet"],
            id="lists",
        ),
        pytest.param({}, [], id="no-data"),
    ],
)
def test_the_mcp_tool_passes_the_data_to_the_cli(kwargs: dict[str, Any], argv: list[str]) -> None:
    import gco_mcp.run_mcp as run_mcp

    with patch("gco_mcp.cli_runner._run_cli", return_value="{}") as run_cli:
        run_mcp.recommend_region(**kwargs)

    assert list(run_cli.call_args.args) == ["capacity", "recommend-region", *argv]
