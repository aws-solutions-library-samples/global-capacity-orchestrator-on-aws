"""EC2 launch outlook for the AWS PCS Region ranking.

A PCS cluster launches its compute nodes from zero, so a Region with a short
Slurm queue can still be a poor place for new work when EC2 cannot supply the
instances its node groups would launch. The PCS ranking
(``MultiRegionCapacityChecker._pcs_recommend``) adds each Region's
:attr:`LaunchOutlook.penalty` to its score. :class:`LaunchOutlookReader` reads
the outlook from the EC2 signal that matches how each compute node group buys
its instances:

* ``SPOT``: the Spot placement score of the instance pool that contains each
  of the group's types (``CapacityChecker.get_spot_placement_score``, the
  pooled request the EKS ranking makes), asked for one instance.
* ``ONDEMAND``: the On-Demand estimate
  (``CapacityChecker.estimate_on_demand_capacity``), which reads the account's
  own recent launch outcomes first and the market signals only without them.
  An On-Demand Capacity Reservation the group's launch template targets is
  not read.
* ``CAPACITY_BLOCK`` and ``INTERRUPTIBLE_CAPACITY_RESERVATION``: no signal.
  Such a group launches only into its own reservation, which neither the Spot
  market nor the Capacity Block offerings on sale describe.

A Region with an idle Slurm node needs no launch, so it is not assessed and
costs no EC2 call. Nor is a Region whose node groups could not be read or can
launch no more instances: the ranking already penalises both. A node group
whose maximum is unknown may still launch, so it is read. A shape-aware
ranking (``--instance-type`` or a GPU count) reads only the node groups that
match the shape, and only the asked-for type of each; an idle node does not
spare it the read, since the node need not be of that shape.

The Region's outlook is the best among its node groups, since Slurm work can
go to any group that can still launch; a group's outlook is the best among
its instance types, since EC2 may launch any of them. Groups and types are
read in the order PCS lists them, and reading stops at the first good one.
A signal that could not be read (a refused or failed call, no data, a type in
no instance pool) is listed in :attr:`LaunchOutlook.not_known` and counts for
nothing, so it never reads as poor capacity. A Region where nothing could be
read has an ``unknown`` outlook, which costs nothing.

Each pool's Spot placement score is asked for once per Region in a ranking,
shared by the Spot and On-Demand reads, and always for one instance, so a pool
and Region stay one request configuration: an account may ask about only so
many distinct configurations in a rolling 24 hours (``MaxConfigLimitExceeded``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from typing import Protocol

from gco.services.structured_logging import sanitize_log_value

from .backends import PcsCapacity, PcsNodeGroup
from .checker import CapacityChecker, SpotPlacementConfigLimitError

logger = logging.getLogger(__name__)

OUTLOOK_GOOD = "good"
OUTLOOK_FAIR = "fair"
OUTLOOK_POOR = "poor"
#: A launch may be needed, but no EC2 signal could be read for it.
OUTLOOK_UNKNOWN = "unknown"
#: No launch is needed (an idle Slurm node) or none is possible, so nothing was read.
OUTLOOK_NOT_ASSESSED = "not_assessed"
#: The outlooks a signal can give, best first.
_RANK = {OUTLOOK_GOOD: 0, OUTLOOK_FAIR: 1, OUTLOOK_POOR: 2}

#: Points a fair or a poor outlook adds to a Region's PCS score, where lower
#: wins. The Slurm queue costs 10 points per pending job and 5 per running
#: one, so a poor outlook weighs as much as 25 pending jobs and a fair one as
#: much as 10: a Region where EC2 is unlikely to supply nodes ranks behind one
#: with a couple of dozen jobs waiting where it is likely to. Both stay under
#: the 500 points of a cluster at its maximum with no idle node and the 1000
#: of an unhealthy cluster or an unreadable source, so on its own the outlook
#: never outweighs those. A good, unknown or unassessed outlook costs nothing.
FAIR_OUTLOOK_PENALTY = 100.0
POOR_OUTLOOK_PENALTY = 250.0
OUTLOOK_PENALTIES: dict[str, float] = {
    OUTLOOK_GOOD: 0.0,
    OUTLOOK_FAIR: FAIR_OUTLOOK_PENALTY,
    OUTLOOK_POOR: POOR_OUTLOOK_PENALTY,
}

#: Regional Spot placement scores (1-10) from 7 up read as good, 4 to 6 as
#: fair and 1 to 3 as poor: the bands the EKS ranking's reason calls high and
#: moderate Spot availability.
GOOD_SPOT_SCORE = 7
FAIR_SPOT_SCORE = 4
#: Instances each Spot placement score is asked for: the ranking does not know
#: the job's node count, and one fixed target keeps one request configuration.
SPOT_TARGET_INSTANCES = 1

#: The On-Demand estimate's availability as an outlook. A type EC2 does not
#: offer in the Region cannot launch there at all. ``unknown`` (no live
#: signal) has no entry: it is a signal that could not be read.
ON_DEMAND_OUTLOOKS: dict[str, str] = {
    "high": OUTLOOK_GOOD,
    "medium": OUTLOOK_FAIR,
    "low": OUTLOOK_POOR,
    "unavailable": OUTLOOK_POOR,
}

#: The signals a reading comes from, and how the outlook's text names them.
SPOT_PLACEMENT_SCORE = "spot_placement_score"
ON_DEMAND_ESTIMATE = "on_demand_estimate"
_SIGNAL_NAMES = {
    SPOT_PLACEMENT_SCORE: "Spot placement score",
    ON_DEMAND_ESTIMATE: "On-Demand estimate",
}
#: What decided an On-Demand estimate (its ``details.availability_source``), in words.
_AVAILABILITY_SOURCES = {
    "launch_outcomes": "this account's recent launches",
    "market_signals": "market signals",
}

#: PCS purchase options (``purchaseOption``) that read a market signal.
SPOT_PURCHASE_OPTION = "SPOT"
ON_DEMAND_PURCHASE_OPTION = "ONDEMAND"
#: Purchase options whose instances launch only into the group's own capacity reservation.
RESERVATION_PURCHASE_OPTIONS = frozenset({"CAPACITY_BLOCK", "INTERRUPTIBLE_CAPACITY_RESERVATION"})


@dataclass
class SignalReading:
    """What one EC2 signal says about launching one instance type of a node group."""

    instance_type: str
    #: :data:`SPOT_PLACEMENT_SCORE` or :data:`ON_DEMAND_ESTIMATE`.
    signal: str
    #: ``good``, ``fair``, ``poor``, or ``unknown`` when the signal could not be read.
    outlook: str
    #: The regional Spot placement score (1-10), or the On-Demand estimate's
    #: availability (``high``, ``medium``, ``low``, ``unavailable``, ``unknown``).
    value: int | str | None = None
    #: The instance pool the Spot placement score describes.
    spot_pool: str | None = None
    #: What decided the On-Demand estimate: ``launch_outcomes`` (the account's
    #: recent launches) or ``market_signals``.
    availability_source: str | None = None
    #: The On-Demand estimate's confidence (0-1).
    confidence: float | None = None
    #: The launch outcomes the On-Demand estimate read, when the capacity
    #: poller recorded any for the type.
    launch_outcomes: dict[str, int] | None = None
    #: Why the signal could not be read; set only for ``unknown``.
    not_known: str | None = None


@dataclass
class GroupOutlook:
    """One compute node group's outlook, the best of its instance types'."""

    name: str
    purchase_option: str
    #: Instances the group may still launch; ``None`` when its maximum is unknown.
    headroom: int | None
    outlook: str
    readings: list[SignalReading] = field(default_factory=list)
    #: Why the group has no reading at all (its purchase option, or no type).
    not_known: str | None = None


@dataclass
class LaunchOutlook:
    """One Region's EC2 launch outlook and what it was read from."""

    outlook: str
    #: Points added to the Region's PCS score (:data:`OUTLOOK_PENALTIES`).
    penalty: float = 0.0
    #: What the outlook rests on (its best reading), or why nothing was read.
    summary: str = ""
    #: The node group the outlook came from; set for good, fair and poor.
    best_group: str | None = None
    #: The node groups read, in order, up to the first good one.
    groups: list[GroupOutlook] = field(default_factory=list)
    #: Each signal that could not be read: ``"<group> <type> <signal>: <why>"``.
    not_known: list[str] = field(default_factory=list)


class _Outlooked(Protocol):
    outlook: str


def spot_score_outlook(score: int) -> str:
    """The outlook of a regional Spot placement score (1-10)."""
    if score >= GOOD_SPOT_SCORE:
        return OUTLOOK_GOOD
    if score >= FAIR_SPOT_SCORE:
        return OUTLOOK_FAIR
    return OUTLOOK_POOR


def _read_until_good[T: _Outlooked](reads: Iterable[T]) -> tuple[list[T], T | None]:
    """Consume ``reads`` up to the first good one: those read, and the best of them.

    The best is ``None`` when none of them has a good, fair or poor outlook.
    """
    done: list[T] = []
    best: T | None = None
    for read in reads:
        done.append(read)
        rank = _RANK.get(read.outlook)
        if rank is None:
            continue
        if best is None or rank < _RANK[best.outlook]:
            best = read
        if rank == _RANK[OUTLOOK_GOOD]:
            break
    return done, best


def _ask_spot_scores(
    checker: CapacityChecker, region: str, instance_type: str
) -> tuple[dict[str, int], str | None]:
    """One Spot placement score request for the type's pool, and why it gave no score."""
    try:
        scores = checker.get_spot_placement_score(
            instance_type, region, target_capacity=SPOT_TARGET_INSTANCES
        )
    except SpotPlacementConfigLimitError:
        return {}, (
            "refused: the account reached its Spot placement configuration limit "
            "(MaxConfigLimitExceeded)"
        )
    except Exception as exc:
        logger.debug(
            "Spot placement score of %s in %s failed: %s",
            sanitize_log_value(instance_type),
            region,
            exc,
        )
        return {}, f"the request failed: {exc}"
    if scores.get("regional", 0) > 0:
        return scores, None
    return scores, "EC2 returned no score"


def _reading_summary(group: GroupOutlook) -> str:
    """What a node group's outlook rests on, its best reading, in words."""
    reading = next(read for read in group.readings if read.outlook == group.outlook)
    if reading.signal == SPOT_PLACEMENT_SCORE:
        detail = f"Spot placement score {reading.value} of 10 for pool {reading.spot_pool}"
    elif reading.value == "unavailable":
        detail = "not offered in the Region"
    else:
        source = _AVAILABILITY_SOURCES.get(reading.availability_source or "", "market signals")
        detail = f"On-Demand availability {reading.value}, from {source}"
    return f"node group {group.name}, {reading.instance_type}: {detail}"


def _not_known(group: GroupOutlook) -> list[str]:
    """One line for each signal of the node group that could not be read."""
    if group.not_known is not None:
        return [f"{group.name}: {group.not_known}"]
    return [
        f"{group.name} {read.instance_type} {_SIGNAL_NAMES[read.signal]}: {read.not_known}"
        for read in group.readings
        if read.not_known is not None
    ]


def outlook_reason(outlook: LaunchOutlook) -> str | None:
    """The PCS ranking's note on a Region's outlook; ``None`` when it was not assessed."""
    if outlook.outlook == OUTLOOK_NOT_ASSESSED:
        return None
    if outlook.outlook == OUTLOOK_UNKNOWN:
        return "EC2 launch outlook unknown (no signal was read)"
    return f"EC2 launch outlook {outlook.outlook} ({outlook.summary})"


class LaunchOutlookReader:
    """Reads the EC2 launch outlook of each Region in one PCS ranking.

    ``checker_factory`` builds the :class:`CapacityChecker` every read goes
    through. It is called on the first read, so a ranking that reads nothing
    (each Region has an idle Slurm node) creates no checker and asks EC2
    nothing. Spot placement scores are kept per Region and instance pool for
    the reader's life, which is one ranking.
    """

    def __init__(self, checker_factory: Callable[[], CapacityChecker]) -> None:
        self._checker_factory = checker_factory
        self._checker: CapacityChecker | None = None
        #: (Region, pool) -> the pool's scores, and why there is no score.
        self._spot_scores: dict[tuple[str, str], tuple[dict[str, int], str | None]] = {}

    def _capacity_checker(self) -> CapacityChecker:
        if self._checker is None:
            self._checker = self._checker_factory()
        return self._checker

    def region_outlook(
        self,
        region: str,
        pcs: PcsCapacity,
        *,
        node_groups: Collection[str] | None = None,
        instance_type: str | None = None,
    ) -> LaunchOutlook:
        """The EC2 launch outlook of the Region's PCS cluster (see the module docstring).

        ``node_groups`` names the groups a shape-aware ranking matched (each
        group's name, or its id when it has none): only they are read, and an
        idle Slurm node does not stand in for a launch. ``instance_type``
        limits each group's reading to that type.
        """
        if pcs.slurm_idle_nodes and node_groups is None:
            return LaunchOutlook(
                OUTLOOK_NOT_ASSESSED, summary="an idle Slurm node can take new work"
            )
        if not pcs.node_groups and "nodes" in pcs.unavailable_signals:
            return LaunchOutlook(
                OUTLOOK_NOT_ASSESSED, summary="the compute node groups could not be read"
            )
        launchable = [
            group
            for group in pcs.node_groups
            if (node_groups is None or (group.name or group.id) in node_groups)
            and (group.headroom is None or group.headroom > 0)
        ]
        if not launchable:
            return LaunchOutlook(
                OUTLOOK_NOT_ASSESSED, summary="no compute node group can launch more instances"
            )
        groups, best = _read_until_good(
            self._group_outlook(region, group, instance_type) for group in launchable
        )
        outlook = LaunchOutlook(
            OUTLOOK_UNKNOWN,
            summary="no EC2 signal was read for a node group that can launch",
            groups=groups,
            not_known=[line for group in groups for line in _not_known(group)],
        )
        if best is not None:
            outlook.outlook = best.outlook
            outlook.penalty = OUTLOOK_PENALTIES[best.outlook]
            outlook.best_group = best.name
            outlook.summary = _reading_summary(best)
        return outlook

    def _group_outlook(
        self, region: str, group: PcsNodeGroup, instance_type: str | None = None
    ) -> GroupOutlook:
        """A node group's outlook from the signal its purchase option reads.

        ``instance_type`` limits the reading to that one of the group's types.
        """
        assessed = GroupOutlook(group.name, group.purchase_option, group.headroom, OUTLOOK_UNKNOWN)
        if group.purchase_option == SPOT_PURCHASE_OPTION:
            read = self._spot_reading
        elif group.purchase_option == ON_DEMAND_PURCHASE_OPTION:
            read = self._on_demand_reading
        elif group.purchase_option in RESERVATION_PURCHASE_OPTIONS:
            assessed.not_known = (
                "launches into its own capacity reservation, whose state is not read"
            )
            return assessed
        else:
            assessed.not_known = (
                f"no EC2 signal is read for purchase option {group.purchase_option}"
            )
            return assessed
        types = [
            name
            for name in group.instance_types
            if instance_type is None or name.lower() == instance_type.lower()
        ]
        assessed.readings, best = _read_until_good(read(region, name) for name in types)
        if best is not None:
            assessed.outlook = best.outlook
        elif not assessed.readings:
            assessed.not_known = (
                f"PCS lists no {instance_type} instance type for the group"
                if instance_type and group.instance_types
                else "PCS lists no instance type for the group"
            )
        return assessed

    def _pool_scores(
        self, region: str, instance_type: str
    ) -> tuple[str | None, dict[str, int], str | None]:
        """The type's instance pool, the pool's Spot placement scores, and why there is no score.

        Asked once per Region and pool. A type in no pool asks nothing (a
        single-type request reads misleadingly low) and has no pool name.
        """
        checker = self._capacity_checker()
        pool = checker.instance_pool_for(instance_type)
        if pool is None:
            return None, {}, "in no instance pool (a single-type request reads misleadingly low)"
        key = (region, pool[0])
        if key not in self._spot_scores:
            self._spot_scores[key] = _ask_spot_scores(checker, region, instance_type)
        scores, not_known = self._spot_scores[key]
        return pool[0], scores, not_known

    def _spot_reading(self, region: str, instance_type: str) -> SignalReading:
        """A Spot type's reading: the regional score of its instance pool."""
        pool, scores, not_known = self._pool_scores(region, instance_type)
        reading = SignalReading(
            instance_type, SPOT_PLACEMENT_SCORE, OUTLOOK_UNKNOWN, spot_pool=pool
        )
        if not_known is not None:
            reading.not_known = not_known
            return reading
        score = int(scores["regional"])
        reading.value = score
        reading.outlook = spot_score_outlook(score)
        return reading

    def _on_demand_reading(self, region: str, instance_type: str) -> SignalReading:
        """An On-Demand type's reading: the On-Demand estimate, given its pool's scores."""
        reading = SignalReading(instance_type, ON_DEMAND_ESTIMATE, OUTLOOK_UNKNOWN)
        _pool, scores, _no_score = self._pool_scores(region, instance_type)
        try:
            estimate = self._capacity_checker().estimate_on_demand_capacity(
                instance_type, region, spot_placement_scores=scores
            )
        except Exception as exc:
            logger.debug(
                "On-Demand estimate of %s in %s failed: %s",
                sanitize_log_value(instance_type),
                region,
                exc,
            )
            reading.not_known = f"the estimate failed: {exc}"
            return reading
        if estimate is None:
            reading.not_known = "no estimate was made"
            return reading
        reading.value = estimate.availability
        reading.confidence = estimate.confidence
        reading.availability_source = estimate.details.get("availability_source")
        reading.launch_outcomes = estimate.details.get("launch_outcomes")
        outlook = ON_DEMAND_OUTLOOKS.get(estimate.availability)
        if outlook is None:
            reading.not_known = "the estimate had no live capacity signal"
        else:
            reading.outlook = outlook
        return reading
