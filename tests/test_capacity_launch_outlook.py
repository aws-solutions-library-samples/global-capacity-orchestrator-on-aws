"""The EC2 launch outlook behind the AWS PCS Region ranking
(`cli/capacity/launch_outlook.py`): each compute node group read by its
purchase option (its pool's Spot placement score for a Spot group, asked once
per Region and pool; the On-Demand estimate, launch outcomes first, for an
On-Demand group; nothing for a reservation-backed group), the best group and
type deciding, reading stopping at the first good one, unread signals listed
and never counted as poor, and no EC2 call for a Region that needs no launch.

The capacity checker is a stub that records what it is asked.
`CapacityChecker.estimate_on_demand_capacity` itself is driven with its own
reads patched, to show it takes the caller's scores instead of asking again.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cli.capacity.backends import PcsCapacity, PcsNodeGroup
from cli.capacity.checker import CapacityChecker, SpotPlacementConfigLimitError
from cli.capacity.launch_outlook import (
    FAIR_OUTLOOK_PENALTY,
    POOR_OUTLOOK_PENALTY,
    LaunchOutlook,
    LaunchOutlookReader,
    outlook_reason,
    spot_score_outlook,
)
from cli.capacity.models import CapacityEstimate, InstanceTypeInfo
from tests._aws import client_error

_REGION = "us-east-1"
_OTHER_REGION = "eu-west-1"
_GPU_POOL = "multi-gpu-4x"


class _StubChecker:
    """Answers the three questions the reader asks, and records each one."""

    def __init__(
        self,
        *,
        pools: dict[str, str] | None = None,
        scores: dict[tuple[str, str], Any] | None = None,
        estimates: dict[tuple[str, str], Any] | None = None,
    ) -> None:
        self.pools = pools or {}
        self.scores = scores or {}
        self.estimates = estimates or {}
        self.score_calls: list[tuple[str, str, int]] = []
        self.estimate_calls: list[tuple[str, str, dict[str, int]]] = []

    def instance_pool_for(self, instance_type: str) -> tuple[str, tuple[str, ...]] | None:
        pool = self.pools.get(instance_type)
        return None if pool is None else (pool, (instance_type,))

    def get_spot_placement_score(
        self, instance_type: str, region: str, target_capacity: int = 1
    ) -> dict[str, int]:
        self.score_calls.append((instance_type, region, target_capacity))
        answer = self.scores[(region, self.pools[instance_type])]
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    def estimate_on_demand_capacity(
        self, instance_type: str, region: str, *, spot_placement_scores: dict[str, int]
    ) -> CapacityEstimate | None:
        self.estimate_calls.append((instance_type, region, spot_placement_scores))
        answer = self.estimates[(region, instance_type)]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _reader(checker: _StubChecker) -> tuple[LaunchOutlookReader, MagicMock]:
    factory = MagicMock(return_value=checker)
    return LaunchOutlookReader(factory), factory


def _group(
    name: str,
    purchase_option: str = "ONDEMAND",
    types: tuple[str, ...] = ("c6i.large",),
    *,
    max_nodes: int | None = 4,
    running: int | None = 0,
) -> PcsNodeGroup:
    return PcsNodeGroup(
        id=f"pcs_{name}",
        name=name,
        status="ACTIVE",
        instance_types=list(types),
        max_nodes=max_nodes,
        running=running,
        purchase_option=purchase_option,
    )


def _pcs(
    *groups: PcsNodeGroup, idle: int | None = 0, unavailable: tuple[str, ...] = ()
) -> PcsCapacity:
    return PcsCapacity(
        deployed=True,
        cluster_id="pcs_0123456789abcdef",
        status="ACTIVE",
        healthy=True,
        node_groups=list(groups),
        slurm_idle_nodes=idle,
        unavailable_signals=list(unavailable),
    )


def _estimate(
    availability: str,
    *,
    source: str | None = "market_signals",
    confidence: float = 0.74,
    outcomes: dict[str, int] | None = None,
) -> CapacityEstimate:
    details: dict[str, Any] = {}
    if source is not None:
        details["availability_source"] = source
    if outcomes is not None:
        details["launch_outcomes"] = outcomes
    return CapacityEstimate(
        instance_type="c6i.large",
        region=_REGION,
        availability_zone=None,
        capacity_type="on-demand",
        availability=availability,
        confidence=confidence,
        details=details,
    )


# ---------------------------------------------------------------------------
# Regions that need no read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pcs", "summary"),
    [
        (_pcs(_group("cpu"), idle=2), "an idle Slurm node can take new work"),
        (_pcs(idle=None, unavailable=("nodes",)), "the compute node groups could not be read"),
        (
            _pcs(_group("cpu", max_nodes=2, running=2), _group("empty", max_nodes=0)),
            "no compute node group can launch more instances",
        ),
    ],
    ids=["idle-node", "node-groups-unreadable", "no-headroom"],
)
def test_a_region_that_needs_no_launch_is_not_assessed(pcs: PcsCapacity, summary: str) -> None:
    reader, factory = _reader(_StubChecker())
    outlook = reader.region_outlook(_REGION, pcs)
    assert outlook == LaunchOutlook("not_assessed", summary=summary)
    # No checker is built, so EC2 is never asked.
    factory.assert_not_called()


def test_a_group_whose_maximum_is_unknown_may_launch_so_it_is_read() -> None:
    checker = _StubChecker(estimates={(_REGION, "c6i.large"): _estimate("high")})
    reader, _factory = _reader(checker)
    # The groups were read; ``nodes`` says only that one maximum is unknown.
    pcs = _pcs(_group("cpu", max_nodes=None), unavailable=("nodes",))
    outlook = reader.region_outlook(_REGION, pcs)
    assert (outlook.outlook, outlook.best_group) == ("good", "cpu")
    assert outlook.groups[0].headroom is None
    assert checker.estimate_calls == [("c6i.large", _REGION, {})]


def test_a_shape_reads_only_its_groups_and_type_and_an_idle_node_does_not_spare_it() -> None:
    checker = _StubChecker(estimates={(_REGION, "p5.48xlarge"): _estimate("medium")})
    reader, _factory = _reader(checker)
    pcs = _pcs(
        _group("cpu"),
        _group("gpu", types=("g6e.12xlarge", "p5.48xlarge")),
        idle=3,
    )
    outlook = reader.region_outlook(_REGION, pcs, node_groups=["gpu"], instance_type="P5.48xlarge")
    assert (outlook.outlook, outlook.best_group) == ("fair", "gpu")
    assert [group.name for group in outlook.groups] == ["gpu"]
    assert checker.estimate_calls == [("p5.48xlarge", _REGION, {})]


def test_a_type_the_group_does_not_list_is_named_as_not_known() -> None:
    checker = _StubChecker()
    reader, _factory = _reader(checker)
    outlook = reader.region_outlook(_REGION, _pcs(_group("cpu")), instance_type="p5.48xlarge")
    assert (outlook.outlook, outlook.penalty) == ("unknown", 0.0)
    assert outlook.not_known == ["cpu: PCS lists no p5.48xlarge instance type for the group"]
    assert checker.estimate_calls == []


def test_spot_score_bands() -> None:
    assert [spot_score_outlook(score) for score in range(1, 11)] == (
        ["poor"] * 3 + ["fair"] * 3 + ["good"] * 4
    )


# ---------------------------------------------------------------------------
# Spot node groups: the pool's Spot placement score
# ---------------------------------------------------------------------------


def test_a_spot_group_reads_its_pools_score_for_one_instance() -> None:
    checker = _StubChecker(
        pools={"g6e.12xlarge": _GPU_POOL}, scores={(_REGION, _GPU_POOL): {"regional": 9}}
    )
    reader, factory = _reader(checker)
    outlook = reader.region_outlook(
        _REGION, _pcs(_group("gpu", "SPOT", ("g6e.12xlarge",), max_nodes=4, running=1))
    )
    assert outlook.outlook == "good"
    assert outlook.penalty == 0.0
    assert outlook.best_group == "gpu"
    assert outlook.summary == (
        f"node group gpu, g6e.12xlarge: Spot placement score 9 of 10 for pool {_GPU_POOL}"
    )
    assert outlook.not_known == []
    [group] = outlook.groups
    assert (group.name, group.purchase_option, group.headroom, group.outlook) == (
        "gpu",
        "SPOT",
        3,
        "good",
    )
    [reading] = group.readings
    assert (reading.signal, reading.value, reading.spot_pool) == (
        "spot_placement_score",
        9,
        _GPU_POOL,
    )
    assert checker.score_calls == [("g6e.12xlarge", _REGION, 1)]
    factory.assert_called_once_with()


def test_each_pool_is_asked_once_per_region_and_shared_with_on_demand_groups() -> None:
    checker = _StubChecker(
        pools={"g6e.12xlarge": _GPU_POOL, "g6e.24xlarge": _GPU_POOL},
        scores={(_REGION, _GPU_POOL): {"regional": 5}, (_OTHER_REGION, _GPU_POOL): {"regional": 2}},
        estimates={(_REGION, "g6e.24xlarge"): _estimate("medium")},
    )
    reader, factory = _reader(checker)
    pcs = _pcs(
        _group("spot", "SPOT", ("g6e.12xlarge", "g6e.24xlarge")),
        _group("ondemand", "ONDEMAND", ("g6e.24xlarge",)),
    )
    outlook = reader.region_outlook(_REGION, pcs)
    other = reader.region_outlook(_OTHER_REGION, _pcs(_group("spot", "SPOT", ("g6e.12xlarge",))))
    # One request per Region for the pool, whichever types and groups share it.
    assert checker.score_calls == [("g6e.12xlarge", _REGION, 1), ("g6e.12xlarge", _OTHER_REGION, 1)]
    # The On-Demand estimate gets the pool's scores instead of asking again.
    assert checker.estimate_calls == [("g6e.24xlarge", _REGION, {"regional": 5})]
    assert [reading.value for reading in outlook.groups[0].readings] == [5, 5]
    assert (outlook.outlook, outlook.penalty, outlook.best_group) == (
        "fair",
        FAIR_OUTLOOK_PENALTY,
        "spot",
    )
    assert (other.outlook, other.penalty) == ("poor", POOR_OUTLOOK_PENALTY)
    # One checker for the whole ranking.
    factory.assert_called_once_with()


@pytest.mark.parametrize(
    ("answer", "not_known"),
    [
        (
            SpotPlacementConfigLimitError("limit"),
            "refused: the account reached its Spot placement configuration limit "
            "(MaxConfigLimitExceeded)",
        ),
        (
            client_error("UnauthorizedOperation", operation="GetSpotPlacementScores"),
            "the request failed: ",
        ),
        ({}, "EC2 returned no score"),
        ({"regional": 0}, "EC2 returned no score"),
    ],
    ids=["config-limit", "denied", "no-score", "zero-score"],
)
def test_a_spot_score_that_cannot_be_read_is_unknown_never_poor(
    answer: Any, not_known: str
) -> None:
    checker = _StubChecker(
        pools={"p5.48xlarge": "hpc-8x-training"}, scores={(_REGION, "hpc-8x-training"): answer}
    )
    reader, _factory = _reader(checker)
    outlook = reader.region_outlook(_REGION, _pcs(_group("gpu", "SPOT", ("p5.48xlarge",))))
    assert (outlook.outlook, outlook.penalty, outlook.best_group) == ("unknown", 0.0, None)
    assert outlook.summary == "no EC2 signal was read for a node group that can launch"
    [reading] = outlook.groups[0].readings
    assert reading.outlook == "unknown"
    assert reading.spot_pool == "hpc-8x-training"
    assert reading.not_known is not None
    assert reading.not_known.startswith(not_known)
    assert outlook.not_known == [f"gpu p5.48xlarge Spot placement score: {reading.not_known}"]


def test_a_spot_type_in_no_pool_asks_nothing() -> None:
    checker = _StubChecker()
    reader, _factory = _reader(checker)
    outlook = reader.region_outlook(_REGION, _pcs(_group("cpu", "SPOT", ("c6i.large",))))
    assert outlook.outlook == "unknown"
    assert outlook.not_known == [
        "cpu c6i.large Spot placement score: in no instance pool "
        "(a single-type request reads misleadingly low)"
    ]
    assert outlook.groups[0].readings[0].spot_pool is None
    assert checker.score_calls == []


# ---------------------------------------------------------------------------
# On-Demand node groups: the On-Demand estimate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("estimate", "outlook", "summary"),
    [
        (
            _estimate(
                "high",
                source="launch_outcomes",
                confidence=0.85,
                outcomes={"hours": 2, "launches_on_demand": 3, "launch_failures_on_demand": 0},
            ),
            "good",
            "On-Demand availability high, from this account's recent launches",
        ),
        (_estimate("medium"), "fair", "On-Demand availability medium, from market signals"),
        (
            _estimate("low", source="launch_outcomes"),
            "poor",
            "On-Demand availability low, from this account's recent launches",
        ),
        (_estimate("unavailable", source=None), "poor", "not offered in the Region"),
    ],
    ids=["launch-outcomes-high", "market-medium", "launch-outcomes-low", "not-offered"],
)
def test_an_on_demand_group_reads_the_on_demand_estimate(
    estimate: CapacityEstimate, outlook: str, summary: str
) -> None:
    checker = _StubChecker(estimates={(_REGION, "c6i.large"): estimate})
    reader, _factory = _reader(checker)
    read = reader.region_outlook(_REGION, _pcs(_group("cpu")))
    assert (read.outlook, read.penalty) == (
        outlook,
        {"good": 0.0, "fair": FAIR_OUTLOOK_PENALTY, "poor": POOR_OUTLOOK_PENALTY}[outlook],
    )
    assert read.summary == f"node group cpu, c6i.large: {summary}"
    [reading] = read.groups[0].readings
    assert reading.signal == "on_demand_estimate"
    assert reading.value == estimate.availability
    assert reading.confidence == estimate.confidence
    assert reading.availability_source == estimate.details.get("availability_source")
    assert reading.launch_outcomes == estimate.details.get("launch_outcomes")
    # A type in no pool asks no Spot placement score and passes no scores on.
    assert checker.estimate_calls == [("c6i.large", _REGION, {})]
    assert checker.score_calls == []


def test_an_on_demand_source_the_reader_does_not_know_reads_as_market_signals() -> None:
    checker = _StubChecker(estimates={(_REGION, "c6i.large"): _estimate("high", source=None)})
    reader, _factory = _reader(checker)
    assert reader.region_outlook(_REGION, _pcs(_group("cpu"))).summary == (
        "node group cpu, c6i.large: On-Demand availability high, from market signals"
    )


@pytest.mark.parametrize(
    ("answer", "not_known"),
    [
        (_estimate("unknown"), "the estimate had no live capacity signal"),
        (None, "no estimate was made"),
        (RuntimeError("offerings lookup failed"), "the estimate failed: offerings lookup failed"),
    ],
    ids=["no-live-signal", "no-estimate", "failed"],
)
def test_an_on_demand_estimate_that_cannot_be_read_is_unknown(answer: Any, not_known: str) -> None:
    checker = _StubChecker(estimates={(_REGION, "c6i.large"): answer})
    reader, _factory = _reader(checker)
    outlook = reader.region_outlook(_REGION, _pcs(_group("cpu")))
    assert (outlook.outlook, outlook.penalty) == ("unknown", 0.0)
    assert outlook.not_known == [f"cpu c6i.large On-Demand estimate: {not_known}"]


# ---------------------------------------------------------------------------
# Node groups no signal describes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("group", "not_known"),
    [
        (
            _group("train", "CAPACITY_BLOCK", ("p5.48xlarge",)),
            "train: launches into its own capacity reservation, whose state is not read",
        ),
        (
            _group("burst", "INTERRUPTIBLE_CAPACITY_RESERVATION"),
            "burst: launches into its own capacity reservation, whose state is not read",
        ),
        (
            _group("future", "SOMETHING_NEW"),
            "future: no EC2 signal is read for purchase option SOMETHING_NEW",
        ),
        (_group("bare", types=()), "bare: PCS lists no instance type for the group"),
    ],
    ids=["capacity-block", "interruptible-reservation", "unknown-option", "no-type"],
)
def test_a_group_without_a_signal_is_listed_and_costs_nothing(
    group: PcsNodeGroup, not_known: str
) -> None:
    checker = _StubChecker()
    reader, _factory = _reader(checker)
    outlook = reader.region_outlook(_REGION, _pcs(group))
    assert (outlook.outlook, outlook.penalty) == ("unknown", 0.0)
    assert outlook.groups[0].readings == []
    assert outlook.not_known == [not_known]
    assert checker.score_calls == checker.estimate_calls == []


# ---------------------------------------------------------------------------
# The best group and type decide
# ---------------------------------------------------------------------------


def test_the_best_group_decides_and_reading_stops_at_the_first_good_one() -> None:
    checker = _StubChecker(
        pools={"g5.xlarge": "single-gpu-24gb", "g6e.12xlarge": _GPU_POOL},
        scores={(_REGION, "single-gpu-24gb"): {"regional": 2}, (_REGION, _GPU_POOL): {}},
        estimates={
            (_REGION, "c6i.large"): _estimate("medium"),
            (_REGION, "m6i.large"): _estimate("high"),
        },
    )
    reader, _factory = _reader(checker)
    pcs = _pcs(
        _group("small", "SPOT", ("g5.xlarge",)),
        _group("full", "SPOT", ("p5.48xlarge",), max_nodes=1, running=1),
        _group("block", "CAPACITY_BLOCK", ("p5.48xlarge",)),
        _group("large", "SPOT", ("g6e.12xlarge",)),
        _group("cpu", "ONDEMAND", ("c6i.large",)),
        _group("general", "ONDEMAND", ("m6i.large",)),
        _group("never", "ONDEMAND", ("r6i.large",)),
    )
    outlook = reader.region_outlook(_REGION, pcs)
    # poor (small), unknown (block, large), fair (cpu), good (general): the
    # group at its maximum is skipped and the one after the good one never read.
    assert [group.name for group in outlook.groups] == ["small", "block", "large", "cpu", "general"]
    assert [group.outlook for group in outlook.groups] == [
        "poor",
        "unknown",
        "unknown",
        "fair",
        "good",
    ]
    assert (outlook.outlook, outlook.penalty, outlook.best_group) == ("good", 0.0, "general")
    assert outlook.not_known == [
        "block: launches into its own capacity reservation, whose state is not read",
        "large g6e.12xlarge Spot placement score: EC2 returned no score",
    ]
    assert [call[0] for call in checker.estimate_calls] == ["c6i.large", "m6i.large"]


def test_an_unread_group_does_not_hide_a_poor_one_and_the_better_of_two_wins() -> None:
    checker = _StubChecker(
        estimates={
            (_REGION, "c6i.large"): _estimate("low"),
            (_REGION, "c7i.large"): _estimate("medium"),
            (_REGION, "m6i.large"): RuntimeError("throttled"),
        }
    )
    reader, _factory = _reader(checker)
    poor = reader.region_outlook(
        _REGION, _pcs(_group("a", types=("m6i.large",)), _group("b", types=("c6i.large",)))
    )
    assert (poor.outlook, poor.penalty, poor.best_group) == ("poor", POOR_OUTLOOK_PENALTY, "b")
    fair = reader.region_outlook(
        _REGION, _pcs(_group("b", types=("c6i.large",)), _group("c", types=("c7i.large",)))
    )
    assert (fair.outlook, fair.best_group) == ("fair", "c")
    # Within a group, the best type decides the same way.
    mixed = reader.region_outlook(_REGION, _pcs(_group("d", types=("c7i.large", "c6i.large"))))
    assert mixed.outlook == "fair"
    assert [reading.outlook for reading in mixed.groups[0].readings] == ["fair", "poor"]


# ---------------------------------------------------------------------------
# The ranking's note, and the checker's On-Demand estimate
# ---------------------------------------------------------------------------


def test_outlook_reason() -> None:
    assert outlook_reason(LaunchOutlook("not_assessed", summary="idle")) is None
    assert outlook_reason(LaunchOutlook("unknown")) == (
        "EC2 launch outlook unknown (no signal was read)"
    )
    assert outlook_reason(LaunchOutlook("poor", summary="node group gpu, p5.48xlarge: x")) == (
        "EC2 launch outlook poor (node group gpu, p5.48xlarge: x)"
    )


def test_the_checkers_on_demand_estimate_takes_the_callers_scores() -> None:
    with patch("cli.capacity.checker.boto3.Session", return_value=MagicMock()):
        checker = CapacityChecker(MagicMock(default_region=_REGION))
    info = InstanceTypeInfo("p5.48xlarge", 192, 2048, 8, "H100", 640)
    outcomes = {
        "launch_failures_on_demand": 2,
        "launch_failures_spot": 0,
        "launches_on_demand": 0,
        "launches_spot": 0,
    }
    with (
        patch.object(checker, "_region_instance_info", return_value=info) as described,
        patch.object(checker, "get_spot_placement_score") as scores,
        patch.object(checker, "get_spot_price_history", return_value=[]) as prices,
        patch.object(checker, "get_on_demand_price", return_value=55.04),
        patch.object(checker, "check_instance_available_in_region", return_value=True),
        patch.object(checker, "get_az_coverage", return_value=1.0),
        patch.object(checker, "get_recent_launch_outcomes", return_value=outcomes),
    ):
        estimate = checker.estimate_on_demand_capacity(
            "p5.48xlarge", _REGION, spot_placement_scores={"regional": 9}
        )
    assert estimate is not None
    # The account's own launches decide first, as in estimate_capacity.
    assert (estimate.capacity_type, estimate.availability) == ("on-demand", "low")
    assert estimate.details["availability_source"] == "launch_outcomes"
    scores.assert_not_called()
    prices.assert_called_once_with("p5.48xlarge", _REGION)
    described.assert_called_once_with("p5.48xlarge", _REGION)
