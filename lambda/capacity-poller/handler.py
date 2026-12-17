"""Capacity poller Lambda for the Historical Capacity Surface.

Invoked on a schedule by an EventBridge rule (see GCOGlobalStack._create_capacity_poller in gco/stacks/global_stack.py).
Snapshots capacity signals via read-only EC2 APIs and writes one item per
watched (instance_type, region) pair into the capacity-history DynamoDB table.

This handler is self-contained (boto3 + stdlib only) and does not import the
CLI/gco packages, matching the convention used by the other GCO Lambdas. It writes
the same DynamoDB item shape that cli/capacity/history.CapacityHistoryStore reads
back.

Control flow is phased because the signals have different shapes:

    Phase 0 — region enablement. A client in the Lambda's default Region calls
        ``DescribeRegions(AllRegions=True, RegionNames=[region])`` for each
        configured Region. Only the authoritative ``not-opted-in`` state is
        skipped. Missing/malformed responses, permission failures, throttling,
        and transport errors remain ``unknown`` and fail open to polling so an
        operational probe failure can never masquerade as deliberately absent
        capacity. Explicitly not-enabled Regions are counted in the return
        payload and receive no snapshots.
    Phase 1 — Spot Placement Scores. AWS documents that
        ``GetSpotPlacementScores`` needs at least three instance types for a
        meaningful answer, so scores are requested per *instance pool* (a
        reviewed set of interchangeable types; see INSTANCE_POOLS in
        scripts/accelerator_catalog.py), once per (pool, target capacity),
        with regions batched at most ``SPS_REGION_BATCH_SIZE`` per request —
        the API returns the top 10 scored regions, so larger batches could
        silently drop a requested region. One shared EC2 client issues every
        SPS request; the API is cross-region regardless of endpoint.
    Phase 2 — completeness. Expected (pool, region, capacity) combinations
        are diffed against those received; only the gaps are re-requested,
        for at most ``SPS_MAX_ATTEMPTS`` total passes so a persistent refusal
        can never run the function toward its timeout.
    Phase 3 — per-region metrics and write. Spot price, AZ count, and
        Capacity Block offerings are inherently per-region, and every Region
        is probed at once through an EC2 client of its own. Spot price history
        is read ``PROBES_PER_REGION`` watched types at a time. Capacity Block
        offerings are asked one (type, duration) pair at a time, paced under
        the Region's EC2 request rate for that API, and stop in time for the
        writes. The API refuses some pairs outright: a Region that does not
        offer Capacity Blocks answers ``InvalidAction``, and a type the Region
        does not offer as Capacity Blocks, or a duration it does not offer for
        the type, answers ``InvalidParameterValue``. The refusals are kept in
        one record per Region in the history table and asked again after
        ``CAPACITY_BLOCK_REFUSAL_RECHECK``. With Capacity Block alerts on,
        the handler's thread then compares the Region's answers with its offer
        record, also kept in the history table, and publishes one SNS message
        listing the pairs newly offered. It writes every pair's snapshot, in
        Region then watch-list order. Failed probes stay absent rather than
        becoming zero; when every signal for a pair fails, no history item is
        written and the summary records an error.

``MaxConfigLimitExceeded`` (the account has asked SPS about too many distinct
configurations in the rolling window) is detected by error code, logged at
warning level, counted separately in the return payload, and the affected
score fields are omitted — an absent metric means "not obtained", never zero.

Environment variables:
    CAPACITY_HISTORY_TABLE_NAME      DynamoDB table to write snapshots to
    WATCH_INSTANCE_TYPES             comma-separated instance types to poll
    ENABLED_REGIONS                  comma-separated regions to poll
    CAPACITY_HISTORY_RETENTION_DAYS  TTL window in days (default 90)
    CAPACITY_BLOCK_DURATION_HOURS    short Capacity Block probe duration (default 24h = 1 day)
    CAPACITY_BLOCK_LONG_DURATION_HOURS
        long Capacity Block probe duration in hours (default 168h = 7 days).
        Set to 0 to skip the long probe. AWS documents durations in 1-day
        increments up to 14 days, then 7-day increments up to 182 days, but
        the API takes fewer: in December 2026 it answered 168h for every type
        us-west-2 offered and refused each longer duration tried (336h, 672h
        and 1512h).
    SPOT_SCORE_TARGET_CAPACITIES
        JSON array of {"target_capacity": int, "metric_field": str} objects,
        e.g. [{"target_capacity": 1, "metric_field": "spot_score"}, ...].
        The stack serializes this from the supported set and naming rule
        exported by cli/capacity/history.py, so the capacity->field mapping
        has exactly one source of truth even though this module cannot import
        it. Default: capacity 1 -> spot_score.
    INSTANCE_POOLS
        JSON array of {"name": str, "members": [str, ...]} objects in
        priority order; the stack serializes it from
        scripts/accelerator_catalog.py INSTANCE_POOLS. Scores are requested
        with a pool's full member list, and a watched type's snapshot records
        the score of the first pool in this order that contains it, under the
        ``spot_pool`` attribute. Watched types in no pool get price/Capacity
        Block metrics but no placement score (deliberate; see
        UNPOOLED_INSTANCE_TYPES in the catalog). Default: no pools, no SPS.
    CAPACITY_BLOCK_ALERT_TOPIC_ARN
        SNS topic for Capacity Block alerts. The stack sets it when
        ``historical.capacity_block_alerts.enabled`` is true; unset or empty
        means no alerts.
    CAPACITY_BLOCK_ALERT_INSTANCE_TYPES
        comma-separated watched types the alerts cover; empty means every
        watched type.
    CAPACITY_POLL_INTERVAL_MINUTES
        the schedule's cadence in minutes (default 15), which is the length
        of the launch-outcome window.
    LAUNCH_OUTCOMES_ENABLED
        ``true`` reads each polled Region's CloudTrail CreateFleet events; the
        stack sets it from ``historical.launch_outcomes``. Unset or anything
        else skips the read.

Note: queue_depth is intentionally not collected here; it is a cluster-level signal
that requires EKS access, which this EC2-only poller does not have. The history
store treats a missing metric as absent, so omitting it is safe.

The poller records two Capacity Block availability tiers per snapshot: the short
duration (``capacity_blocks_available`` / ``capacity_blocks_total``) and the long
duration (``capacity_blocks_long_available`` / ``capacity_blocks_long_total``), so
history captures whether *extended-term* blocks (e.g. a week-long P5 block) are
available, not just the soonest 1-day block.

With launch outcomes on, Phase 3 also reads each Region's CloudTrail
CreateFleet events of the poll interval that ended ``LAUNCH_OUTCOME_LAG`` ago,
on a worker of its own, and each watched type's snapshot records
``launch_failures_on_demand`` / ``launch_failures_spot`` (the instance type and
Availability Zone pools EC2 refused for lack of capacity) and
``launches_on_demand`` / ``launches_spot`` (the instances it launched). EC2 has
no On-Demand availability API; these are the account's own launches, by EKS
Auto Mode, AWS PCS or anything else that calls CreateFleet. The fields are
absent when the Region's read failed or was cut short, and zero when it found
nothing.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import statistics
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import batched
from typing import Any, Literal

import boto3

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``lambda_handler`` -> ``diagrams/code_diagrams/lambda/capacity-poller/handler.lambda_handler.html``
#     (PNG: ``diagrams/code_diagrams/lambda/capacity-poller/handler.lambda_handler.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


logger = logging.getLogger()
logger.setLevel(logging.INFO)

DEFAULT_RETENTION_DAYS = 90
SPOT_PRICE_LOOKBACK_DAYS = 7

# Short Capacity Block probe: the smallest valid block (1 day), captures
# soonest-available capacity. Long probe: a week-long block, so the history
# surface can answer "is a block longer than a day available?" for alerting
# and trend analysis. In December 2026 the API took a week for every type it
# offered in us-west-2 and refused every duration of two weeks or more tried,
# the earlier 63-day default included; the poller never recorded a long-tier
# value with that default.
# Both are configurable via the CAPACITY_BLOCK_DURATION_HOURS /
# CAPACITY_BLOCK_LONG_DURATION_HOURS env vars.
DEFAULT_BLOCK_DURATION_HOURS = 24
DEFAULT_LONG_BLOCK_DURATION_HOURS = 7 * 24  # 168h = 7 days

# GetSpotPlacementScores returns the top 10 scored regions. Requesting more
# regions than the response can name would let a region drop out silently, so
# region batches never exceed this bound.
SPS_REGION_BATCH_SIZE = 10

# Total request passes for Spot Placement Scores: one initial pass plus
# bounded retries of whatever combinations are still missing. Three passes of
# a handful of (pool, capacity) requests complete in seconds, nowhere near the
# 14-minute function timeout, and a combination still missing afterwards is
# reported in the return payload rather than chased indefinitely.
SPS_MAX_ATTEMPTS = 3
# Spot price probes in flight against one Region's EC2 API. A call takes about
# 1.8 s, and the poller that made one call at a time spent 425 s on one
# Region's 79 watched types (three calls each; December 2026). Four at a time
# keep a Region near two calls a second, far below EC2's rate for describe
# calls, and every Region gets a pool of its own, so Regions do not wait for
# one another.
PROBES_PER_REGION = 4

# EC2 meters DescribeCapacityBlockOfferings with a bucket of its own per
# account and Region: 10 requests, refilled at 0.15 a second, one every 6.7 s
# (https://docs.aws.amazon.com/ec2/latest/devguide/ec2-api-throttling.html).
# The poller that sent its calls unpaced made 158 a run in one Region and was
# throttled. Each Region's calls are now paced under that bucket, client-side.
# Other callers in the account share the bucket, and EC2 refills it in steps
# rather than smoothly, so a call can still be throttled: the pacer then
# empties its copy of the bucket, and the pair is asked once more at the end
# of the pass.
CAPACITY_BLOCK_BURST = 10
CAPACITY_BLOCK_REFILL_PER_SECOND = 0.15

# A refusal is asked again after this long, so a type or Region that starts
# offering Capacity Blocks is picked up within a day.
CAPACITY_BLOCK_REFUSAL_RECHECK = timedelta(days=1)

# The refusal record's sort key, and the refusal key that stands for the whole
# Region (no instance type is named "*").
REFUSALS_SK = "capacity-block-refusals"
REGION_REFUSAL_KEY = "*"

# The sort key of a Region's Capacity Block offer record, which the alerts
# compare each run's answers with.
OFFERS_SK = "capacity-block-offers"

# The Capacity Block alert counters, reported in the summary.
CAPACITY_BLOCK_ALERT_COUNTERS = (
    "alerts_published",
    "pairs_newly_offered",
    "regions_baselined",
    "failures",
)

# Launch outcomes. EC2 publishes no On-Demand availability, but the account's
# own launches show it: EKS Auto Mode and AWS PCS launch through CreateFleet,
# and CloudTrail records each call with its response. CloudTrail makes an
# event available within minutes, so a run reads the poll interval that ended
# this long before it.
LAUNCH_OUTCOME_LAG = timedelta(minutes=10)
# The schedule's cadence when CAPACITY_POLL_INTERVAL_MINUTES is not set.
DEFAULT_POLL_INTERVAL_MINUTES = 15
# LookupEvents returns at most 50 events a page and takes two calls a second
# per account and Region. A Region's read stops after 20 pages (1,000 events,
# about ten seconds of calls) and then records nothing, since the pages left
# could change every count.
LOOKUP_EVENTS_PAGE_SIZE = 50
LOOKUP_EVENTS_MAX_PAGES = 20
LOOKUP_EVENTS_PER_SECOND = 2.0
# The EC2 Fleet error codes of a pool EC2 had no capacity for. Quota and
# configuration refusals, such as MaxSpotInstanceCountExceeded and
# VcpuLimitExceeded, are counted apart and are not capacity failures.
CAPACITY_ERROR_CODES = frozenset({"InsufficientInstanceCapacity", "UnfulfillableCapacity"})
# The snapshot attribute of each (outcome, purchase option) count. The names
# are LAUNCH_OUTCOME_FIELDS of cli/capacity/history.py, which reads them back.
LAUNCH_OUTCOME_FIELD_OF = {
    ("failure", "on-demand"): "launch_failures_on_demand",
    ("failure", "spot"): "launch_failures_spot",
    ("launch", "on-demand"): "launches_on_demand",
    ("launch", "spot"): "launches_spot",
}
LAUNCH_OUTCOME_FIELDS = tuple(LAUNCH_OUTCOME_FIELD_OF.values())
# The purchase options CloudTrail names in an entry's ``lifecycle``.
LIFECYCLES = ("on-demand", "spot")
# The launch-outcome counters, reported in the summary.
LAUNCH_OUTCOME_COUNTERS = (
    "regions_read",
    "regions_cut_short",
    "regions_failed",
    "pages",
    "events",
    "skipped_events",
    "capacity_failures",
    "non_capacity_errors",
    "launches",
)

# The Capacity Block passes stop asking this long before the function's
# timeout, which leaves time to write every snapshot.
CAPACITY_BLOCK_DEADLINE_MARGIN_SECONDS = 60
# The time budget assumed when no Lambda context is passed (a local run): the
# function's 14-minute timeout.
DEFAULT_RUN_SECONDS = 14 * 60

# The error codes AWS throttles a call with. EC2's is RequestLimitExceeded.
THROTTLING_CODES = frozenset({"RequestLimitExceeded", "Throttling", "ThrottlingException"})

# The Capacity Block pass's counters, reported in the summary.
CAPACITY_BLOCK_COUNTERS = (
    "calls",
    "refused",
    "skipped_refused",
    "throttled",
    "deferred",
    "failed",
)

# Fallback capacity->field mapping when SPOT_SCORE_TARGET_CAPACITIES is not
# set: the pre-pool behavior of a single implicit target capacity of 1,
# recorded in the original spot_score field.
DEFAULT_TARGET_CAPACITIES: tuple[tuple[int, str], ...] = ((1, "spot_score"),)


def _split_csv(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _to_decimal(value: Any) -> Any:
    """Convert floats to Decimal for DynamoDB; pass other types through."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return value


def _error_code(exc: Exception) -> str | None:
    """Return the AWS error code carried by a botocore ClientError-shaped exception.

    Duck-typed off the ``response`` attribute rather than importing botocore,
    keeping this module's import surface to boto3 + stdlib.
    """
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None
    error = response.get("Error")
    if not isinstance(error, dict):
        return None
    code = error.get("Code")
    return code if isinstance(code, str) else None


def _parse_target_capacities(raw: str | None) -> tuple[tuple[int, str], ...]:
    """Parse SPOT_SCORE_TARGET_CAPACITIES into ((capacity, metric_field), ...).

    The stack derives the mapping from cli/capacity/history.py, so this
    parser only enforces shape. Malformed configuration raises rather than
    silently collecting under wrong field names.
    """
    if not raw or not raw.strip():
        return DEFAULT_TARGET_CAPACITIES
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"SPOT_SCORE_TARGET_CAPACITIES is not valid JSON: {exc}") from exc
    if not isinstance(parsed, list) or not parsed:
        raise ValueError(
            "SPOT_SCORE_TARGET_CAPACITIES must be a non-empty JSON array of "
            f'{{"target_capacity", "metric_field"}} objects, got {parsed!r}'
        )
    capacities: list[tuple[int, str]] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            raise ValueError(f"SPOT_SCORE_TARGET_CAPACITIES entries must be objects, got {entry!r}")
        capacity = entry.get("target_capacity")
        field = entry.get("metric_field")
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity <= 0:
            raise ValueError(
                f"SPOT_SCORE_TARGET_CAPACITIES target_capacity must be a positive "
                f"integer, got {capacity!r}"
            )
        if not isinstance(field, str) or not field:
            raise ValueError(
                f"SPOT_SCORE_TARGET_CAPACITIES metric_field must be a non-empty "
                f"string, got {field!r}"
            )
        capacities.append((capacity, field))
    return tuple(capacities)


def _parse_instance_pools(raw: str | None) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Parse INSTANCE_POOLS into ((pool_name, member_types), ...) in priority order.

    A pool with fewer than three members would reintroduce the depressed-score
    bug this poller exists to fix, so malformed pool configuration raises
    instead of being polled.
    """
    if not raw or not raw.strip():
        return ()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"INSTANCE_POOLS is not valid JSON: {exc}") from exc
    if not isinstance(parsed, list):
        raise ValueError(
            f'INSTANCE_POOLS must be a JSON array of {{"name", "members"}}, got {parsed!r}'
        )
    pools: list[tuple[str, tuple[str, ...]]] = []
    seen: set[str] = set()
    for entry in parsed:
        if not isinstance(entry, dict):
            raise ValueError(f"INSTANCE_POOLS entries must be objects, got {entry!r}")
        name = entry.get("name")
        members = entry.get("members")
        if not isinstance(name, str) or not name:
            raise ValueError(f"INSTANCE_POOLS pool name must be a non-empty string, got {name!r}")
        if name in seen:
            raise ValueError(f"INSTANCE_POOLS declares pool {name!r} more than once")
        if (
            not isinstance(members, list)
            or not all(isinstance(member, str) and member for member in members)
            or len(set(members)) < 3
        ):
            raise ValueError(
                f"INSTANCE_POOLS pool {name!r} must list at least three distinct "
                f"instance types (GetSpotPlacementScores needs three for a "
                f"meaningful score), got {members!r}"
            )
        seen.add(name)
        pools.append((name, tuple(members)))
    return tuple(pools)


def _pool_for_instance_type(
    pools: tuple[tuple[str, tuple[str, ...]], ...], instance_type: str
) -> tuple[str, tuple[str, ...]] | None:
    """Return the first pool in priority order containing instance_type, if any."""
    for name, members in pools:
        if instance_type in members:
            return (name, members)
    return None


def _region_enablement_status(region: str) -> Literal["enabled", "not-enabled", "unknown"]:
    """Classify account opt-in state without contacting the target endpoint.

    ``DescribeRegions(AllRegions=True)`` is authoritative for explicit
    ``not-opted-in`` state. Permission, throttling, transport, and malformed
    responses remain unknown and are polled so operational failure cannot be
    reported as intentionally absent capacity.
    """
    try:
        ec2 = boto3.client("ec2")
        response = ec2.describe_regions(AllRegions=True, RegionNames=[region])
        rows = response.get("Regions", [])
        match = next((row for row in rows if row.get("RegionName") == region), None)
        if match is None:
            logger.warning(
                "region-enablement probe for %s returned no matching region; polling it as unknown",
                region,
            )
            return "unknown"
        opt_in_status = match.get("OptInStatus")
        if opt_in_status == "not-opted-in":
            logger.info("region %s is explicitly not opted in; skipping it", region)
            return "not-enabled"
        if opt_in_status in {"opt-in-not-required", "opted-in"}:
            return "enabled"
        logger.warning(
            "region-enablement probe for %s returned unknown OptInStatus %r; polling it",
            region,
            opt_in_status,
        )
        return "unknown"
    except Exception as exc:
        code = _error_code(exc)
        logger.warning(
            "region-enablement ec2:DescribeRegions probe for %s failed (%s); polling it as "
            "unknown so the per-region calls expose any real operational failure",
            region,
            code or type(exc).__name__,
        )
        return "unknown"


def _regional_scores_from_response(response: dict[str, Any], regions: set[str]) -> dict[str, int]:
    """Extract region -> regional score from one GetSpotPlacementScores page.

    AZ-level records (carrying AvailabilityZoneId) and regions outside the
    requested batch are ignored.
    """
    scores: dict[str, int] = {}
    for rec in response.get("SpotPlacementScores", []):
        if "AvailabilityZoneId" in rec:
            continue
        region = rec.get("Region")
        if region in regions and rec.get("Score") is not None:
            scores[region] = int(rec["Score"])
    return scores


def _collect_spot_placement_scores(
    ec2: Any,
    pools: tuple[tuple[str, tuple[str, ...]], ...],
    target_capacities: tuple[tuple[int, str], ...],
    regions: list[str],
) -> tuple[dict[tuple[str, str, int], int], dict[str, int]]:
    """Collect pooled Spot Placement Scores for every (pool, region, capacity).

    Issues one request per (pool, target capacity, region batch) against a
    single EC2 client, then re-requests only the missing combinations for at
    most SPS_MAX_ATTEMPTS total passes. Returns the score mapping and the
    counters for the structured summary; a MaxConfigLimitExceeded refusal is
    logged distinctly, counted, and leaves its combinations absent.
    """
    scores: dict[tuple[str, str, int], int] = {}
    counters = {
        "requests_issued": 0,
        "config_limit_refusals": 0,
    }
    expected = {
        (name, region, capacity)
        for name, _members in pools
        for region in regions
        for capacity, _field in target_capacities
    }

    for attempt in range(1, SPS_MAX_ATTEMPTS + 1):
        requested_this_pass = False
        for name, members in pools:
            for capacity, _field in target_capacities:
                missing_regions = [
                    region for region in regions if (name, region, capacity) not in scores
                ]
                if not missing_regions:
                    continue
                if attempt > 1:
                    logger.info(
                        "retrying spot placement scores (attempt %d/%d) for pool=%s "
                        "capacity=%d regions=%s",
                        attempt,
                        SPS_MAX_ATTEMPTS,
                        name,
                        capacity,
                        missing_regions,
                    )
                for batch in batched(missing_regions, SPS_REGION_BATCH_SIZE, strict=False):
                    requested_this_pass = True
                    batch_set = set(batch)
                    kwargs: dict[str, Any] = {
                        "InstanceTypes": list(members),
                        "TargetCapacity": capacity,
                        "TargetCapacityUnitType": "units",
                        "RegionNames": list(batch),
                        "SingleAvailabilityZone": False,
                    }
                    try:
                        while True:
                            counters["requests_issued"] += 1
                            response = ec2.get_spot_placement_scores(**kwargs)
                            for region, score in _regional_scores_from_response(
                                response, batch_set
                            ).items():
                                scores[(name, region, capacity)] = score
                            next_token = response.get("NextToken")
                            if not next_token:
                                break
                            kwargs["NextToken"] = next_token
                    except Exception as exc:
                        if _error_code(exc) == "MaxConfigLimitExceeded":
                            counters["config_limit_refusals"] += 1
                            logger.warning(
                                "spot placement scores REFUSED (MaxConfigLimitExceeded) for "
                                "pool=%s capacity=%d regions=%s: the account has queried too "
                                "many distinct SPS configurations in the rolling window; the "
                                "affected score fields are omitted from this cycle's snapshots",
                                name,
                                capacity,
                                list(batch),
                            )
                        else:
                            logger.warning(
                                "spot placement scores failed for pool=%s capacity=%d "
                                "regions=%s: %s",
                                name,
                                capacity,
                                list(batch),
                                exc,
                            )
        if not requested_this_pass:
            break

    missing = sorted(expected - set(scores))
    if missing:
        logger.warning(
            "spot placement scores missing after %d attempt(s) for %d combination(s): %s",
            SPS_MAX_ATTEMPTS,
            len(missing),
            missing,
        )
    counters["combinations_expected"] = len(expected)
    counters["combinations_received"] = len(expected) - len(missing)
    counters["combinations_missing_after_retry"] = len(missing)
    return scores, counters


def _spot_price_summary(ec2: Any, instance_type: str) -> tuple[float | None, int | None]:
    """Return (mean latest price, AZ count), preserving probe failure as None.

    Every page is read: an AZ whose price did not change in the window has a
    single, oldest entry (its price as of the window's start), which can be on
    a later page. A failure on any page is a probe failure.
    """
    end = datetime.now(UTC)
    start = end - timedelta(days=SPOT_PRICE_LOOKBACK_DAYS)
    try:
        pages = list(
            ec2.get_paginator("describe_spot_price_history").paginate(
                InstanceTypes=[instance_type],
                ProductDescriptions=["Linux/UNIX"],
                StartTime=start,
                EndTime=end,
            )
        )
    except Exception as exc:
        logger.warning("spot price history failed for %s: %s", instance_type, exc)
        return None, None
    history = [item for page in pages for item in page.get("SpotPriceHistory", [])]
    latest_by_az: dict[str, float] = {}
    for item in history:
        az = item.get("AvailabilityZone")
        if az and az not in latest_by_az:
            latest_by_az[az] = float(item["SpotPrice"])
    if not latest_by_az:
        return None, 0
    return round(statistics.fmean(latest_by_az.values()), 6), len(latest_by_az)


def _capacity_block_offerings(ec2: Any, instance_type: str, duration_hours: int) -> tuple[int, int]:
    """Count one (type, duration) pair's Capacity Block offerings and their instances.

    Every page is read. A failure on any page raises, so the caller can tell a
    refusal from an outage and never records a partial count. A successful
    empty response is ``(0, 0)``, a real zero.
    """
    pages = ec2.get_paginator("describe_capacity_block_offerings").paginate(
        InstanceType=instance_type,
        InstanceCount=1,
        CapacityDurationHours=duration_hours,
    )
    offerings = [offer for page in pages for offer in page.get("CapacityBlockOfferings", [])]
    return len(offerings), sum(int(offer.get("InstanceCount", 0)) for offer in offerings)


class _Pacer:
    """A client-side copy of one Region's request bucket for an API.

    One paces DescribeCapacityBlockOfferings, another CloudTrail LookupEvents.

    The bucket starts full. ``acquire`` takes a token, sleeping first until one
    has refilled when the bucket is empty, and returns ``False`` without
    sleeping when that token would come after ``deadline``, so a Region's
    calls stop in time for the run's writes. A (type, duration) pair takes one
    token: every probe answered with a single page in December 2026.
    """

    def __init__(
        self,
        deadline: float,
        *,
        burst: float,
        refill_per_second: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._deadline = deadline
        self._burst = burst
        self._refill_per_second = refill_per_second
        self._clock = clock
        self._sleep = sleep
        self._tokens = burst
        self._updated = clock()

    def _refill(self) -> float:
        now = self._clock()
        refilled = (now - self._updated) * self._refill_per_second
        self._tokens = min(self._burst, self._tokens + refilled)
        self._updated = now
        return now

    def acquire(self) -> bool:
        now = self._refill()
        wait = max(0.0, (1 - self._tokens) / self._refill_per_second)
        if now + wait > self._deadline:
            return False
        if wait:
            self._sleep(wait)
            self._refill()
        self._tokens -= 1
        return True

    def drain(self) -> None:
        """Empty the bucket: EC2 throttled a call, so its own bucket is empty."""
        self._refill()
        self._tokens = 0.0


def _pair_key(instance_type: str, duration_hours: int) -> str:
    """The key of a (type, duration) pair in a Region's refusal and offer records."""
    return f"{instance_type}#{duration_hours}"


def _refusals_pk(region: str) -> str:
    """The partition key of ``region``'s refusal record.

    A snapshot's key is ``<instance type>#<Region>``, and no instance type
    starts with ``_``. The record has no ``instance_type`` attribute, so the
    ``by-timestamp`` index, which readers query by instance type, leaves it out.
    """
    return f"_capacity-block-refusals#{region}"


def _recently_refused(refused: dict[str, str], key: str, now: datetime) -> bool:
    """Whether ``key`` was refused less than ``CAPACITY_BLOCK_REFUSAL_RECHECK`` before ``now``.

    A refusal time that does not parse, or lies in the future, is not recent,
    so its pair is asked again.
    """
    refused_at = refused.get(key)
    if refused_at is None:
        return False
    try:
        age = now - datetime.fromisoformat(refused_at)
    except TypeError, ValueError:
        return False
    return timedelta(0) <= age < CAPACITY_BLOCK_REFUSAL_RECHECK


def _load_refusals(table: Any, region: str) -> dict[str, str]:
    """``region``'s recorded refusals: each refusal key and the ISO time of its refusal.

    A read failure, or a record that is not the expected shape, reads as no
    refusals: the Region's pairs are asked again, which costs calls but no
    data.
    """
    try:
        response = table.get_item(Key={"pk": _refusals_pk(region), "sk": REFUSALS_SK})
    except Exception as exc:
        logger.warning("could not read the Capacity Block refusals for %s: %s", region, exc)
        return {}
    item = response.get("Item") if isinstance(response, dict) else None
    refused = item.get("refused") if isinstance(item, dict) else None
    if not isinstance(refused, dict):
        return {}
    return {str(key): value for key, value in refused.items() if isinstance(value, str)}


def _save_refusals(
    table: Any, region: str, refused: dict[str, str], now: datetime, retention_days: int
) -> None:
    """Record ``region``'s refusals; the record expires like the snapshots beside it."""
    table.put_item(
        Item={
            "pk": _refusals_pk(region),
            "sk": REFUSALS_SK,
            "refused": refused,
            "updated_at": now.isoformat(),
            "ttl": int((now + timedelta(days=retention_days)).timestamp()),
        }
    )


#: One Region's Capacity Block pass: the ``(offerings, instances)`` of every
#: (type, duration) pair the API answered, the Region's refusals after the
#: pass, and the pass's counters (``CAPACITY_BLOCK_COUNTERS``).
_CapacityBlockPass = tuple[dict[tuple[str, int], tuple[int, int]], dict[str, str], dict[str, int]]


def _capacity_block_pass(
    ec2: Any,
    region: str,
    instance_types: list[str],
    durations: tuple[int, ...],
    refused: dict[str, str],
    now: datetime,
    pacer: _Pacer,
) -> _CapacityBlockPass:
    """Ask one Region for every pair's Capacity Block offerings, one call at a time.

    The API refuses three kinds of request. ``InvalidAction`` means the Region
    offers no Capacity Blocks, and its other pairs are skipped. An
    ``InvalidParameterValue`` saying the type "is not supported for Capacity
    Blocks" refuses the type at every duration, and any other
    ``InvalidParameterValue`` ("The duration is not valid") refuses the pair.
    A refusal is skipped until ``CAPACITY_BLOCK_REFUSAL_RECHECK`` has passed,
    and an answer clears it. A throttled pair empties the pacer's bucket and
    is asked once more after the others. Any other failure, or a second
    throttle, leaves the pair absent for this run only, and so does a pair the
    pacer has no time left for (deferred). Pairs with no refusal on record go
    first, so the daily rechecks never take the time of the pairs asked every
    run. Refusals of pairs no longer polled are dropped.
    """
    pairs = [(instance_type, hours) for instance_type in instance_types for hours in durations]
    polled = {REGION_REFUSAL_KEY, *(_pair_key(*pair) for pair in pairs)}
    refused = {key: value for key, value in refused.items() if key in polled}
    results: dict[tuple[str, int], tuple[int, int]] = {}
    counters = dict.fromkeys(CAPACITY_BLOCK_COUNTERS, 0)
    queue = deque(sorted(pairs, key=lambda pair: _pair_key(*pair) in refused))
    throttled_once: set[tuple[str, int]] = set()
    while queue:
        instance_type, hours = pair = queue.popleft()
        key = _pair_key(instance_type, hours)
        if _recently_refused(refused, REGION_REFUSAL_KEY, now) or _recently_refused(
            refused, key, now
        ):
            counters["skipped_refused"] += 1
            continue
        if not pacer.acquire():
            counters["deferred"] += 1
            continue
        counters["calls"] += 1
        try:
            results[pair] = _capacity_block_offerings(ec2, instance_type, hours)
        except Exception as exc:
            code = _error_code(exc)
            if code in THROTTLING_CODES:
                counters["throttled"] += 1
                pacer.drain()
                if pair not in throttled_once:
                    throttled_once.add(pair)
                    queue.append(pair)
                    continue
            if code == "InvalidAction":
                refused_keys = [REGION_REFUSAL_KEY]
            elif code == "InvalidParameterValue":
                type_wide = "not supported for Capacity Blocks" in str(exc)
                refused_keys = [
                    _pair_key(instance_type, refused_hours)
                    for refused_hours in (durations if type_wide else (hours,))
                ]
            else:
                counters["failed"] += 1
                logger.warning(
                    "capacity block offerings failed for %s in %s (%sh): %s",
                    instance_type,
                    region,
                    hours,
                    exc,
                )
                continue
            counters["refused"] += 1
            for refused_key in refused_keys:
                refused[refused_key] = now.isoformat()
            logger.debug(
                "capacity blocks refused for %s in %s (%sh): %s", instance_type, region, hours, exc
            )
        else:
            refused.pop(key, None)
            refused.pop(REGION_REFUSAL_KEY, None)
    return results, refused, counters


def _offers_pk(region: str) -> str:
    """The partition key of ``region``'s Capacity Block offer record.

    Like the refusal record, it starts with ``_`` and has no ``instance_type``
    attribute, so the ``by-timestamp`` index leaves it out.
    """
    return f"_capacity-block-offers#{region}"


def _load_offers(table: Any, region: str) -> dict[str, str] | None:
    """``region``'s recorded offers: each offered pair's key and when it was first seen offered.

    ``None`` when the Region has no record yet, or one that is not the
    expected shape: the run then records a baseline and sends no alert. A read
    failure raises, so the caller skips the Region's alerts for the run rather
    than alerting from a guess.
    """
    response = table.get_item(Key={"pk": _offers_pk(region), "sk": OFFERS_SK})
    item = response.get("Item") if isinstance(response, dict) else None
    offered = item.get("offered") if isinstance(item, dict) else None
    if not isinstance(offered, dict):
        return None
    return {str(key): value for key, value in offered.items() if isinstance(value, str)}


def _save_offers(
    table: Any, region: str, offered: dict[str, str], now: datetime, retention_days: int
) -> None:
    """Record ``region``'s offers; the record expires like the snapshots beside it."""
    table.put_item(
        Item={
            "pk": _offers_pk(region),
            "sk": OFFERS_SK,
            "offered": offered,
            "updated_at": now.isoformat(),
            "ttl": int((now + timedelta(days=retention_days)).timestamp()),
        }
    )


def _update_offers(
    recorded: dict[str, str],
    pairs: list[tuple[str, int]],
    block_results: dict[tuple[str, int], tuple[int, int]],
    now: datetime,
) -> tuple[dict[str, str], list[tuple[str, int]]]:
    """A Region's offers after this run's pass, and the pairs newly offered in it.

    A pair is offered when EC2 answered it this run with at least one
    instance: it keeps the time it was first seen offered, or takes ``now``
    and is newly offered. A pair answered with none leaves the record, so a
    later offer is new again. A pair EC2 did not answer this run (refused,
    throttled, deferred or failed) keeps what the record says: unknown is not
    gone. Offers of pairs no longer in ``pairs`` are dropped.
    """
    keys = {_pair_key(*pair) for pair in pairs}
    offered = {key: seen for key, seen in recorded.items() if key in keys}
    newly: list[tuple[str, int]] = []
    for pair in pairs:
        answer = block_results.get(pair)
        if answer is None:
            continue
        key = _pair_key(*pair)
        _offerings, instances = answer
        if instances <= 0:
            offered.pop(key, None)
        elif key not in offered:
            offered[key] = now.isoformat()
            newly.append(pair)
    return offered, newly


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _alert_message(
    region: str, offers: list[tuple[str, int, int, int]], now: datetime
) -> tuple[str, str]:
    """The subject and body of ``region``'s alert for its newly offered pairs.

    Each offer is (instance type, duration in hours, offerings, instances).
    SNS takes an ASCII subject shorter than 100 characters; this one stays
    near 50. The body ends with the command that lists each offer.
    """
    subject = f"GCO: Capacity Blocks offered in {region} ({len(offers)} new)"
    lines = [
        f"The GCO capacity poller found new Capacity Block offerings in {region} "
        f"at {now.isoformat()}:",
        "",
        *(
            f"- {instance_type}, {hours}-hour blocks: {_counted(offerings, 'offering')}, "
            f"{_counted(instances, 'instance')}"
            for instance_type, hours, offerings, instances in offers
        ),
        "",
        "To see them with their dates and prices, run:",
        *(
            f"gco capacity find-blocks -i {instance_type} -r {region} --duration-hours {hours}"
            for instance_type, hours, _offerings, _instances in offers
        ),
    ]
    return subject, "\n".join(lines)


def _alert_new_offers(
    table: Any,
    sns: Any,
    topic_arn: str,
    region: str,
    pairs: list[tuple[str, int]],
    block_results: dict[tuple[str, int], tuple[int, int]],
    now: datetime,
    retention_days: int,
) -> dict[str, int]:
    """Publish one alert for ``region``'s newly offered pairs and record its offers.

    ``pairs`` are the (type, duration) pairs the alerts cover. A Region with
    no record yet records a baseline and sends nothing. A failed publish
    leaves the record as it was, so the next run announces the pairs again,
    and a failed read skips the Region for the run. A failure is a warning
    and a ``failures`` count, never a failed poll. Returns the
    ``CAPACITY_BLOCK_ALERT_COUNTERS``.
    """
    counters = dict.fromkeys(CAPACITY_BLOCK_ALERT_COUNTERS, 0)
    try:
        recorded = _load_offers(table, region)
    except Exception as exc:
        counters["failures"] += 1
        logger.warning(
            "could not read the Capacity Block offers for %s, so it gets no alert this run: %s",
            region,
            exc,
        )
        return counters
    offered, newly = _update_offers(recorded or {}, pairs, block_results, now)
    if recorded is None:
        counters["regions_baselined"] += 1
    elif newly:
        counters["pairs_newly_offered"] += len(newly)
        subject, message = _alert_message(
            region, [(*pair, *block_results[pair]) for pair in newly], now
        )
        try:
            sns.publish(TopicArn=topic_arn, Subject=subject, Message=message)
        except Exception as exc:
            counters["failures"] += 1
            logger.warning(
                "could not publish the Capacity Block alert for %s; the next run tries again: %s",
                region,
                exc,
            )
            return counters
        counters["alerts_published"] += 1
    try:
        _save_offers(table, region, offered, now, retention_days)
    except Exception as exc:
        counters["failures"] += 1
        logger.warning("could not record the Capacity Block offers for %s: %s", region, exc)
    return counters


def _launch_window(now: datetime, interval_minutes: int) -> tuple[datetime, datetime]:
    """The launch-outcome window of a run: the poll interval that ended ``LAUNCH_OUTCOME_LAG`` ago.

    A run at ``now`` reads ``[now - lag - interval, now - lag)``, so
    consecutive runs read consecutive windows.
    """
    end = now - LAUNCH_OUTCOME_LAG
    return end - timedelta(minutes=interval_minutes), end


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _set_items(value: Any) -> list[Any]:
    """The entries of a set in an EC2 response, as CloudTrail records the response.

    An empty set is ``""``, one entry is ``{"item": {...}}`` and several are
    ``{"item": [...]}``; ``instanceIds`` holds its strings the same way.
    """
    item = _as_dict(value).get("item")
    if item is None:
        return []
    return item if isinstance(item, list) else [item]


def _launch_outcomes(
    events: list[dict[str, Any]], end: datetime
) -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    """Each instance type's ``LAUNCH_OUTCOME_FIELDS`` counts in a Region's CreateFleet events.

    A capacity failure is not the call's ``errorCode``: an instant fleet's call
    succeeds and lists what EC2 could not launch in its ``errorSet``. An entry
    with a ``CAPACITY_ERROR_CODES`` code refuses one instance type and
    Availability Zone pool, counted once for its purchase option however often
    it was asked; any other code, a quota or configuration refusal, counts in
    ``non_capacity_errors`` only. Each instance in ``fleetInstanceSet`` is a
    launch. An event with a top-level ``errorCode`` (a dry run, a refused call)
    or no readable record is skipped, and one at or after ``end`` is left to
    the next run. Returns the counts by instance type and the event counters.
    """
    refused: dict[tuple[str, str], set[str]] = {}
    launched: dict[tuple[str, str], set[str]] = {}
    counters = {"events": 0, "skipped_events": 0, "non_capacity_errors": 0}
    for event in events:
        event_time = event.get("EventTime")
        if isinstance(event_time, datetime) and event_time >= end:
            continue
        try:
            record = json.loads(event.get("CloudTrailEvent") or "")
        except TypeError, ValueError:
            record = None
        if not isinstance(record, dict) or record.get("errorCode"):
            counters["skipped_events"] += 1
            continue
        counters["events"] += 1
        fleet = _as_dict(_as_dict(record.get("responseElements")).get("CreateFleetResponse"))
        for entry in map(_as_dict, _set_items(fleet.get("errorSet"))):
            overrides = _as_dict(_as_dict(entry.get("launchTemplateAndOverrides")).get("overrides"))
            instance_type, lifecycle = overrides.get("instanceType"), entry.get("lifecycle")
            if entry.get("errorCode") not in CAPACITY_ERROR_CODES:
                counters["non_capacity_errors"] += 1
            elif isinstance(instance_type, str) and lifecycle in LIFECYCLES:
                zone = overrides.get("availabilityZone") or overrides.get("availabilityZoneId")
                refused.setdefault((instance_type, lifecycle), set()).add(str(zone))
        for entry in map(_as_dict, _set_items(fleet.get("fleetInstanceSet"))):
            instance_type, lifecycle = entry.get("instanceType"), entry.get("lifecycle")
            if isinstance(instance_type, str) and lifecycle in LIFECYCLES:
                instances = launched.setdefault((instance_type, lifecycle), set())
                instances.update(map(str, _set_items(entry.get("instanceIds"))))
    outcomes: dict[str, dict[str, int]] = {}
    for kind, pools in (("failure", refused), ("launch", launched)):
        for (instance_type, lifecycle), members in pools.items():
            fields = outcomes.setdefault(instance_type, dict.fromkeys(LAUNCH_OUTCOME_FIELDS, 0))
            fields[LAUNCH_OUTCOME_FIELD_OF[(kind, lifecycle)]] = len(members)
    counters["capacity_failures"] = sum(map(len, refused.values()))
    counters["launches"] = sum(map(len, launched.values()))
    return outcomes, counters


#: One Region's launch-outcome read: each instance type's
#: ``LAUNCH_OUTCOME_FIELDS`` counts, or ``None`` when the read failed or was
#: cut short, and the read's counters (``LAUNCH_OUTCOME_COUNTERS``).
_LaunchRead = tuple[dict[str, dict[str, int]] | None, dict[str, int]]


def _read_launch_outcomes(
    cloudtrail: Any, region: str, start: datetime, end: datetime, pacer: _Pacer
) -> _LaunchRead:
    """Read ``region``'s CreateFleet events of ``[start, end)`` from CloudTrail and count them.

    Pages are read one call per pacer token, at most
    ``LOOKUP_EVENTS_MAX_PAGES`` of them. The first failure, a throttle
    included, ends the read, which is never retried; so do the page cap and a
    page the pacer has no time for. A read that does not reach its last page
    returns no counts, since an unread page could change any of them: it is
    logged, and the run goes on.
    """
    counters = dict.fromkeys(LAUNCH_OUTCOME_COUNTERS, 0)
    kwargs: dict[str, Any] = {
        "LookupAttributes": [{"AttributeKey": "EventName", "AttributeValue": "CreateFleet"}],
        "StartTime": start,
        "EndTime": end,
        "MaxResults": LOOKUP_EVENTS_PAGE_SIZE,
    }
    events: list[dict[str, Any]] = []
    while True:
        capped = counters["pages"] >= LOOKUP_EVENTS_MAX_PAGES
        if capped or not pacer.acquire():
            counters["regions_cut_short"] = 1
            logger.warning(
                "CloudTrail CreateFleet events for %s: stopped at %s after %d page(s) with "
                "events left, so its snapshots record no launch outcomes this run",
                region,
                "the page cap" if capped else "the run's deadline",
                counters["pages"],
            )
            return None, counters
        try:
            response = cloudtrail.lookup_events(**kwargs)
        except Exception as exc:
            counters["regions_failed"] = 1
            logger.warning(
                "CloudTrail CreateFleet events for %s could not be read (%s), so its "
                "snapshots record no launch outcomes this run",
                region,
                _error_code(exc) or exc,
            )
            return None, counters
        counters["pages"] += 1
        events.extend(response.get("Events", []))
        next_token = response.get("NextToken")
        if not next_token:
            break
        kwargs["NextToken"] = next_token
    outcomes, event_counters = _launch_outcomes(events, end)
    counters.update(event_counters)
    counters["regions_read"] = 1
    return outcomes, counters


def _launch_read_result(future: Future[_LaunchRead] | None, region: str) -> _LaunchRead:
    """``region``'s launch-outcome read; no counts when it was not asked for or crashed."""
    if future is None:
        return None, {}
    try:
        return future.result()
    except Exception as exc:
        logger.exception("the launch-outcome read for %s failed: %s", region, exc)
        return None, {"regions_failed": 1}


def _capacity_block_deadline(context: Any) -> float:
    """The ``time.monotonic()`` reading at which the Capacity Block passes stop asking.

    The CloudTrail reads of launch outcomes stop then too.

    The remaining time comes from the Lambda context; a local run without one
    assumes ``DEFAULT_RUN_SECONDS``.
    """
    remaining_ms = getattr(context, "get_remaining_time_in_millis", lambda: None)()
    remaining = (
        remaining_ms / 1000
        if isinstance(remaining_ms, int | float) and not isinstance(remaining_ms, bool)
        else DEFAULT_RUN_SECONDS
    )
    return time.monotonic() + max(0.0, remaining - CAPACITY_BLOCK_DEADLINE_MARGIN_SECONDS)


def _accumulate(totals: dict[str, int], counts: dict[str, int]) -> None:
    """Add one Region's ``counts`` to the run's ``totals``."""
    for name, count in counts.items():
        totals[name] += count


def _alert_pairs(
    instance_types: list[str], alert_types: set[str], durations: tuple[int, ...]
) -> list[tuple[str, int]]:
    """The (type, duration) pairs the Capacity Block alerts cover, in watch order.

    Those of the alert list's types, or of every watched type when it is empty.
    """
    return [
        (instance_type, hours)
        for instance_type in instance_types
        if not alert_types or instance_type in alert_types
        for hours in durations
    ]


def _launch_outcome_summary(
    window: tuple[datetime, datetime] | None, counters: dict[str, int]
) -> dict[str, Any]:
    """The summary's ``launch_outcomes`` section: the window read, if any, and the counters."""
    start, end = window if window is not None else (None, None)
    return {
        "enabled": window is not None,
        "window_start": start.isoformat() if start else None,
        "window_end": end.isoformat() if end else None,
        **counters,
    }


def _build_item(
    instance_type: str,
    region: str,
    now: datetime,
    retention_days: int,
    spot_scores: dict[str, int],
    spot_pool: str | None,
    spot_price: float | None,
    az_count: int | None,
    blocks_available: int | None,
    blocks_total: int | None,
    long_blocks_available: int | None = None,
    long_blocks_total: int | None = None,
    region_launch_outcomes: dict[str, dict[str, int]] | None = None,
) -> dict[str, Any]:
    """Assemble a DynamoDB item matching the CapacityHistoryStore schema.

    ``spot_scores`` maps metric field name (spot_score, spot_score_at_N) to
    the pooled score value; ``spot_pool`` names the pool those scores were
    requested for and is recorded only when at least one score was obtained,
    so refused or unpooled snapshots carry neither the fields nor a dangling
    attribution. Per-Region probe values remain optional: ``None`` means the
    API call failed and the field is omitted, while a successful empty
    Capacity Block response is recorded as a real zero.
    ``region_launch_outcomes`` is the Region's launch-outcome read: ``None``
    when there was none, which leaves the launch fields out (unknown);
    otherwise a type it does not name launched and failed nothing (zeros).
    """
    ts = now.isoformat()
    item: dict[str, Any] = {
        "pk": f"{instance_type}#{region}",
        "sk": ts,
        "instance_type": instance_type,
        "region": region,
        "timestamp": ts,
        "ttl": int((now + timedelta(days=retention_days)).timestamp()),
    }
    for field, score in spot_scores.items():
        item[field] = score
    if spot_scores and spot_pool is not None:
        item["spot_pool"] = spot_pool
    if spot_price is not None:
        item["spot_price"] = _to_decimal(spot_price)
    if az_count is not None:
        item["az_count"] = az_count
    if blocks_available is not None:
        item["capacity_blocks_available"] = blocks_available
    if blocks_total is not None:
        item["capacity_blocks_total"] = blocks_total
    # Long-duration tier is omitted entirely when the long probe is disabled
    # (CAPACITY_BLOCK_LONG_DURATION_HOURS=0), so the store treats it as absent
    # rather than recording a misleading zero.
    if long_blocks_available is not None:
        item["capacity_blocks_long_available"] = long_blocks_available
    if long_blocks_total is not None:
        item["capacity_blocks_long_total"] = long_blocks_total
    if region_launch_outcomes is not None:
        item.update(
            region_launch_outcomes.get(instance_type, dict.fromkeys(LAUNCH_OUTCOME_FIELDS, 0))
        )
    return item


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Snapshot capacity signals for every watched (instance_type, region) pair."""
    table_name = os.environ.get("CAPACITY_HISTORY_TABLE_NAME")
    if not table_name:
        raise ValueError("CAPACITY_HISTORY_TABLE_NAME environment variable is required")

    instance_types = _split_csv(os.environ.get("WATCH_INSTANCE_TYPES"))
    configured_regions = _split_csv(os.environ.get("ENABLED_REGIONS"))
    retention_days = int(
        os.environ.get("CAPACITY_HISTORY_RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS))
    )
    block_duration_hours = int(
        os.environ.get("CAPACITY_BLOCK_DURATION_HOURS", str(DEFAULT_BLOCK_DURATION_HOURS))
    )
    long_block_duration_hours = int(
        os.environ.get("CAPACITY_BLOCK_LONG_DURATION_HOURS", str(DEFAULT_LONG_BLOCK_DURATION_HOURS))
    )
    target_capacities = _parse_target_capacities(os.environ.get("SPOT_SCORE_TARGET_CAPACITIES"))
    pools = _parse_instance_pools(os.environ.get("INSTANCE_POOLS"))
    alert_topic_arn = os.environ.get("CAPACITY_BLOCK_ALERT_TOPIC_ARN", "").strip()
    alert_types = set(_split_csv(os.environ.get("CAPACITY_BLOCK_ALERT_INSTANCE_TYPES")))
    poll_interval_minutes = int(
        os.environ.get("CAPACITY_POLL_INTERVAL_MINUTES", str(DEFAULT_POLL_INTERVAL_MINUTES))
    )
    read_launch_outcomes = os.environ.get("LAUNCH_OUTCOMES_ENABLED", "").strip().lower() == "true"

    if not instance_types:
        logger.warning("WATCH_INSTANCE_TYPES is empty; nothing to poll")
    if not configured_regions:
        logger.warning("ENABLED_REGIONS is empty; nothing to poll")

    now = datetime.now(UTC)
    written = 0
    errors = 0

    # Phase 0 — region enablement pre-check. A not-enabled region would fail
    # every API call in ways the per-type error isolation below would swallow,
    # which is exactly the "absent data that is really a failure" class this
    # poller must not produce.
    regions: list[str] = []
    regions_skipped_not_enabled: list[str] = []
    regions_enablement_unknown: list[str] = []
    for region in configured_regions:
        enablement = _region_enablement_status(region)
        if enablement == "not-enabled":
            regions_skipped_not_enabled.append(region)
            continue
        regions.append(region)
        if enablement == "unknown":
            regions_enablement_unknown.append(region)

    # Phase 1 + 2 — pooled, batched, multi-capacity SPS with bounded
    # completeness retry. Only pools containing at least one watched type are
    # requested, but each request carries the pool's full member list: the
    # score is a property of the whole pool, and shrinking the list to the
    # watched subset would change (and potentially depress) the measurement.
    watched = set(instance_types)
    relevant_pools = tuple(
        (name, members) for name, members in pools if watched.intersection(members)
    )
    unpooled_watch_types = sorted(
        itype for itype in watched if _pool_for_instance_type(pools, itype) is None
    )
    if unpooled_watch_types:
        logger.info(
            "%d watched instance type(s) belong to no instance pool and get no placement "
            "score (price and Capacity Block metrics are still recorded): %s",
            len(unpooled_watch_types),
            unpooled_watch_types,
        )
    sps_client = boto3.client("ec2")
    scores, sps_counters = _collect_spot_placement_scores(
        sps_client, relevant_pools, target_capacities, regions
    )

    # Phase 3 — per-region price and Capacity Block metrics, then assemble and
    # write. Every Region gets its own EC2 client, created here before any
    # probe runs (a boto3 client is thread-safe once created, but creating one
    # from the shared default session is not), a pool of PROBES_PER_REGION
    # spot price workers, and a Capacity Block worker in a pool the Regions
    # share. Only this thread uses the table resource (boto3 resources are not
    # thread-safe): it reads a Region's refusals before the Region's pass
    # starts, and afterwards records them if they changed, reads and records
    # its offers when alerts are on, and writes the Region's snapshots, in
    # Region then watch-list order. The long tier is
    # asked only when it is on and differs from the short tier; when the two
    # are equal, the long fields repeat the short tier's answer.
    table = boto3.resource("dynamodb").Table(table_name)
    durations: tuple[int, ...] = (block_duration_hours,)
    if long_block_duration_hours > 0 and long_block_duration_hours != block_duration_hours:
        durations += (long_block_duration_hours,)
    deadline = _capacity_block_deadline(context)
    block_counters = dict.fromkeys(CAPACITY_BLOCK_COUNTERS, 0)
    regions_not_offered: list[str] = []
    # Capacity Block alerts, when a topic is configured; this thread
    # publishes them after each Region's pass.
    sns = boto3.client("sns") if alert_topic_arn else None
    alert_pairs = _alert_pairs(instance_types, alert_types, durations)
    alert_counters = dict.fromkeys(CAPACITY_BLOCK_ALERT_COUNTERS, 0)
    # Launch outcomes, when on, are read from each Region's CloudTrail on a
    # worker of their own, paced at the API's rate and within the deadline.
    launch_window = _launch_window(now, poll_interval_minutes) if read_launch_outcomes else None
    launch_counters = dict.fromkeys(LAUNCH_OUTCOME_COUNTERS, 0)
    with contextlib.ExitStack() as running:
        block_pool = running.enter_context(
            ThreadPoolExecutor(max_workers=max(1, len(regions)), thread_name_prefix="blocks")
        )
        launch_pool = running.enter_context(
            ThreadPoolExecutor(max_workers=max(1, len(regions)), thread_name_prefix="launches")
        )
        launch_reads: dict[str, Future[_LaunchRead]] = {}
        recorded: dict[str, dict[str, str]] = {}
        block_passes: dict[str, Future[_CapacityBlockPass]] = {}
        prices: dict[tuple[str, str], Future[tuple[float | None, int | None]]] = {}
        for region in regions:
            ec2 = boto3.client("ec2", region_name=region)
            price_pool = running.enter_context(
                ThreadPoolExecutor(max_workers=PROBES_PER_REGION, thread_name_prefix=region)
            )
            recorded[region] = _load_refusals(table, region)
            pacer = _Pacer(
                deadline,
                burst=CAPACITY_BLOCK_BURST,
                refill_per_second=CAPACITY_BLOCK_REFILL_PER_SECOND,
            )
            block_passes[region] = block_pool.submit(
                _capacity_block_pass,
                ec2,
                region,
                instance_types,
                durations,
                recorded[region],
                now,
                pacer,
            )
            for instance_type in instance_types:
                prices[(region, instance_type)] = price_pool.submit(
                    _spot_price_summary, ec2, instance_type
                )
            if launch_window is not None:
                start, end = launch_window
                launch_reads[region] = launch_pool.submit(
                    _read_launch_outcomes,
                    boto3.client("cloudtrail", region_name=region),
                    region,
                    start,
                    end,
                    _Pacer(deadline, burst=1, refill_per_second=LOOKUP_EVENTS_PER_SECOND),
                )
        for region in regions:
            block_results: dict[tuple[str, int], tuple[int, int]] = {}
            refused = recorded[region]
            region_counters: dict[str, int] = {}
            try:
                block_results, refused, region_counters = block_passes[region].result()
            except Exception as exc:
                logger.exception("the Capacity Block pass for %s failed: %s", region, exc)
            _accumulate(block_counters, region_counters)
            if _recently_refused(refused, REGION_REFUSAL_KEY, now):
                regions_not_offered.append(region)
            if refused != recorded[region]:
                try:
                    _save_refusals(table, region, refused, now, retention_days)
                except Exception as exc:
                    logger.warning(
                        "could not record the Capacity Block refusals for %s: %s", region, exc
                    )
            logger.info(
                "capacity blocks in %s: %s",
                region,
                " ".join(f"{name}={count}" for name, count in region_counters.items()),
            )
            outcomes, read_counters = _launch_read_result(launch_reads.get(region), region)
            _accumulate(launch_counters, read_counters)
            if sns is not None:
                _accumulate(
                    alert_counters,
                    _alert_new_offers(
                        table,
                        sns,
                        alert_topic_arn,
                        region,
                        alert_pairs,
                        block_results,
                        now,
                        retention_days,
                    ),
                )
            for instance_type in instance_types:
                try:
                    spot_price, az_count = prices[(region, instance_type)].result()
                    blocks_available, blocks_total = block_results.get(
                        (instance_type, block_duration_hours), (None, None)
                    )
                    long_available, long_total = (
                        block_results.get((instance_type, long_block_duration_hours), (None, None))
                        if long_block_duration_hours > 0
                        else (None, None)
                    )
                    pool = _pool_for_instance_type(pools, instance_type)
                    spot_scores: dict[str, int] = {}
                    spot_pool: str | None = None
                    if pool is not None:
                        pool_name, _members = pool
                        spot_pool = pool_name
                        for capacity, field in target_capacities:
                            value = scores.get((pool_name, region, capacity))
                            if value is not None:
                                spot_scores[field] = value
                    signal_obtained = bool(spot_scores) or any(
                        value is not None
                        for value in (
                            spot_price,
                            az_count,
                            blocks_available,
                            blocks_total,
                            long_available,
                            long_total,
                        )
                    )
                    if not signal_obtained:
                        errors += 1
                        logger.warning(
                            "all capacity probes failed for %s/%s; skipping history write "
                            "rather than recording false zero capacity",
                            instance_type,
                            region,
                        )
                        continue
                    item = _build_item(
                        instance_type,
                        region,
                        now,
                        retention_days,
                        spot_scores,
                        spot_pool,
                        spot_price,
                        az_count,
                        blocks_available,
                        blocks_total,
                        long_available,
                        long_total,
                        outcomes,
                    )
                    table.put_item(Item=item)
                    written += 1
                except Exception as exc:
                    errors += 1
                    logger.exception("failed to record %s/%s: %s", instance_type, region, exc)

    summary: dict[str, Any] = {
        "written": written,
        "errors": errors,
        "timestamp": now.isoformat(),
        "regions_polled": regions,
        "regions_skipped_not_enabled": regions_skipped_not_enabled,
        "regions_enablement_unknown": regions_enablement_unknown,
        "sps": {
            **sps_counters,
            "pools": len(relevant_pools),
            "target_capacities": [capacity for capacity, _field in target_capacities],
            "unpooled_watch_types": len(unpooled_watch_types),
        },
        "capacity_blocks": {
            **block_counters,
            "durations_hours": list(durations),
            "regions_not_offered": regions_not_offered,
        },
        "capacity_block_alerts": {"enabled": sns is not None, **alert_counters},
        "launch_outcomes": _launch_outcome_summary(launch_window, launch_counters),
    }
    logger.info(
        "capacity poll complete: written=%d errors=%d sps_requests=%d sps_received=%d/%d "
        "sps_missing=%d config_limit_refusals=%d regions_skipped=%d "
        "regions_enablement_unknown=%d %s cb_regions_not_offered=%d "
        "cb_alerts_published=%d cb_pairs_newly_offered=%d %s",
        written,
        errors,
        summary["sps"]["requests_issued"],
        summary["sps"]["combinations_received"],
        summary["sps"]["combinations_expected"],
        summary["sps"]["combinations_missing_after_retry"],
        summary["sps"]["config_limit_refusals"],
        len(regions_skipped_not_enabled),
        len(regions_enablement_unknown),
        " ".join(f"cb_{name}={block_counters[name]}" for name in CAPACITY_BLOCK_COUNTERS),
        len(regions_not_offered),
        alert_counters["alerts_published"],
        alert_counters["pairs_newly_offered"],
        " ".join(f"lo_{name}={launch_counters[name]}" for name in LAUNCH_OUTCOME_COUNTERS),
    )
    return summary
