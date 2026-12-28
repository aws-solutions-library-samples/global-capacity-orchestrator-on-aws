"""Whether to wait for capacity where a job's data is, or move the data to capacity elsewhere.

``gco capacity stay-or-move`` compares running a job in the Region that holds
its input data, once capacity comes there (a Capacity Block, a future-dated
On-Demand Capacity Reservation), with copying the data to another Region and
running there. Every option is priced from the same parts:

* moving: what :mod:`cli.capacity.data_locality` prices for bringing the
  inputs there (the AWS Price List's inter-Region rate per GB), plus the
  copy's S3 Standard storage for the length of the job;
* compute: the instances' On-Demand price for the job's hours, or the upfront
  fee of the Region's earliest Capacity Block when the blocks set the waits;
* waiting: the days until the job can start (where the data is, the wait for
  capacity; elsewhere, that Region's own wait or the copy, whichever ends
  later), each costing the caller's price of a day's delay plus, when the
  data would leave S3 Standard after the job, the storage the wait keeps
  paying for.

The break-even wait is the wait where the data is at which staying costs as
much as moving: the move's start plus its extra cost (moving and the compute
difference) over the cost of a day's wait. When only storage prices the wait,
the data's size cancels out: ``days in a month x transfer price per GB / hold
price per GB-month``, about 28 days for a $0.02 per GB transfer against a
$0.022 per GB-month hold. A delay cost that does not depend on the size makes
the break-even grow with the data: in proportion when the data stays in S3
Standard, and toward that storage-only figure when it would be archived or
deleted.

Prices are read at run time, from the AWS Price List and EC2, through
callables the caller can replace. What cannot be read is reported, not
guessed: an unknown price leaves unknown every total and break-even that
needs it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import boto3

from . import blocks
from .data_locality import (
    PRICE_LIST_REGION,
    DataInput,
    RegionTransfer,
    TransferPriceList,
    first_tier_usd,
    format_gb,
    format_usd,
    transfer_costs,
)

#: What happens to the input data once the job is done (``--after-job``).
AFTER_JOB_KEEP = "keep"
AFTER_JOB_ARCHIVE = "archive"
AFTER_JOB_DELETE = "delete"
AFTER_JOB_CHOICES = (AFTER_JOB_KEEP, AFTER_JOB_ARCHIVE, AFTER_JOB_DELETE)
_AFTER_JOB_WORDS = {
    AFTER_JOB_KEEP: "kept in S3 Standard after the job",
    AFTER_JOB_ARCHIVE: "archived to S3 Glacier Deep Archive after the job",
    AFTER_JOB_DELETE: "deleted after the job",
}

#: A month as storage prices count it on average (8,760 hours a year over 12),
#: the figure the AWS Pricing Calculator uses.
HOURS_PER_MONTH = 730.0
DAYS_PER_MONTH = HOURS_PER_MONTH / 24
_SECONDS_PER_DAY = 86_400

#: Where an option's wait comes from: ``--wait-days`` for a Region that holds
#: the data; taken as now for a Region that does not; the Region's earliest
#: Capacity Block; or not known.
WAIT_GIVEN = "given"
WAIT_NOW = "now"
WAIT_CAPACITY_BLOCK = "capacity_block"
WAIT_UNKNOWN = "unknown"

#: What an option's compute cost is: the On-Demand price for the job's hours, a
#: Capacity Block's upfront fee, or not priced (no instance type was named, so
#: the compute is taken to cost the same everywhere and left out).
COMPUTE_ON_DEMAND = "on_demand"
COMPUTE_CAPACITY_BLOCK = "capacity_block"
COMPUTE_NOT_PRICED = "not_priced"

#: How a move compares with staying: staying costs less while the wait where
#: the data is stays under ``break_even_days``; staying costs less at any wait
#: (nothing prices the wait, and the move costs more); the move costs less even
#: with capacity there now; or a price or a wait the comparison needs is unknown.
BREAK_EVEN_DAYS = "days"
BREAK_EVEN_ANY_WAIT = "any_wait"
BREAK_EVEN_NEVER = "never"
BREAK_EVEN_UNKNOWN = "unknown"

#: The Price List products of the two storage classes priced: (service code,
#: ``volumeType``, usage type after its Region prefix such as ``USW2-``).
_S3_STANDARD = ("AmazonS3", "Standard", "TimedStorage-ByteHrs")
_DEEP_ARCHIVE = ("AmazonS3GlacierDeepArchive", "Glacier Deep Archive", "TimedStorage-GDA-ByteHrs")

#: Looks up the On-Demand USD per hour of an instance type in a Region.
type HourlyPrice = Callable[[str, str], float | None]
#: Searches Capacity Blocks the way ``CapacityChecker.find_capacity_blocks`` does.
type BlockFinder = Callable[..., Mapping[str, Any]]


def storage_price(price_list: Iterable[Any], usage: str) -> float | None:
    """The first-tier USD per GB-month of the product whose usage type is ``usage``.

    ``price_list`` is a ``GetProducts`` answer's ``PriceList``; ``usage`` is
    the usage type without its Region prefix (``TimedStorage-ByteHrs`` matches
    us-east-1's ``TimedStorage-ByteHrs`` and us-west-2's
    ``USW2-TimedStorage-ByteHrs``). A product that does not parse is skipped.
    """
    pattern = re.compile(rf"(?:[A-Z0-9]+-)?{re.escape(usage)}")
    for raw in price_list:
        try:
            product = json.loads(raw) if isinstance(raw, str) else raw
            usage_type = str(product["product"]["attributes"].get("usagetype", ""))
        except AttributeError, KeyError, TypeError, ValueError:
            continue
        price = first_tier_usd(product) if pattern.fullmatch(usage_type) else None
        if price is not None:
            return price
    return None


def _pricing_client() -> Any:
    return boto3.client("pricing", region_name=PRICE_LIST_REGION)


class StoragePriceList:
    """S3 Standard and S3 Glacier Deep Archive prices per GB-month, from the AWS Price List.

    One ``GetProducts`` call per storage class and Region, cached for the
    object's life. The first tier is used: the volume tiers count all of an
    account's storage in the Region, which is not known here. After a refusal
    it asks no more; ``notes`` says what is unknown and why.
    """

    def __init__(self, client_factory: Callable[[], Any] | None = None) -> None:
        self._client_factory = client_factory or _pricing_client
        self._client: Any = None
        self._refused = False
        self._prices: dict[tuple[str, str], float | None] = {}
        self.notes: list[str] = []

    def standard(self, region: str) -> float | None:
        """USD per GB-month in S3 Standard in ``region``, or ``None``."""
        return self._price(_S3_STANDARD, region, "S3 Standard")

    def deep_archive(self, region: str) -> float | None:
        """USD per GB-month in S3 Glacier Deep Archive in ``region``, or ``None``."""
        return self._price(_DEEP_ARCHIVE, region, "S3 Glacier Deep Archive")

    def _price(self, product: tuple[str, str, str], region: str, label: str) -> float | None:
        service, volume, usage = product
        key = (service, region)
        if key in self._prices:
            return self._prices[key]
        if self._refused:
            return None
        try:
            if self._client is None:
                self._client = self._client_factory()
            response = self._client.get_products(
                ServiceCode=service,
                Filters=[
                    {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
                    {"Type": "TERM_MATCH", "Field": "volumeType", "Value": volume},
                ],
                MaxResults=100,
            )
        except Exception as exc:  # prices are optional: what needs them is reported unknown
            self._refused = True
            self.notes.append(
                f"S3 storage prices are unknown: the AWS Price List could not be read ({exc})"
            )
            return None
        price = storage_price(response.get("PriceList") or [], usage)
        self._prices[key] = price
        if price is None:
            self.notes.append(f"The AWS Price List has no {label} storage price for {region}")
        return price


def block_duration_hours(hours: float) -> int:
    """The shortest Capacity Block duration that covers a job of ``hours``, else the longest."""
    options = blocks.capacity_block_duration_hours()
    return next((option for option in options if option >= hours), options[-1])


def _parse_time(value: Any) -> datetime | None:
    """An ISO 8601 time as an aware datetime (UTC when it names no zone), or ``None``."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def earliest_blocks(offerings: Iterable[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """Each Region's offering that starts first; of two that start together, the cheaper.

    An offering without a Region or a readable start is skipped.
    """
    best: dict[str, tuple[tuple[datetime, float], Mapping[str, Any]]] = {}
    for offering in offerings:
        region = offering.get("region")
        start = _parse_time(offering.get("start_date"))
        if not region or start is None:
            continue
        fee = offering.get("upfront_fee_usd")
        key = (start, float(fee) if isinstance(fee, int | float) else float("inf"))
        if region not in best or key < best[region][0]:
            best[str(region)] = (key, offering)
    return {region: offering for region, (_key, offering) in best.items()}


@dataclass(frozen=True)
class BlockSearch:
    """The earliest Capacity Block for the job in each Region searched.

    ``duration_hours`` is the block length asked for
    (:func:`block_duration_hours`); ``refused`` says, per Region, why EC2
    searched nothing there; ``notes`` says what else limits the search.
    """

    duration_hours: int
    earliest: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    refused: Mapping[str, str] = field(default_factory=dict)
    notes: tuple[str, ...] = ()


def search_capacity_blocks(
    find: BlockFinder,
    instance_type: str,
    regions: Sequence[str],
    *,
    instance_count: int,
    hours: float,
) -> BlockSearch:
    """Search ``regions`` for a block of ``instance_count`` x ``instance_type`` covering ``hours``.

    ``find`` is ``CapacityChecker.find_capacity_blocks``. A search that fails
    as a whole leaves every Region without a block, and a note says why.
    """
    duration = block_duration_hours(hours)
    notes: list[str] = []
    if hours > duration:
        notes.append(
            f"A Capacity Block lasts at most {duration // 24} days; the job is priced as one "
            "block of that length"
        )
    try:
        report = find(
            instance_type, list(regions), instance_count=instance_count, duration_hours=duration
        )
    except Exception as exc:  # the waits stay unknown; the rest of the comparison goes on
        return BlockSearch(
            duration, notes=(*notes, f"Capacity Blocks could not be searched: {exc}")
        )
    if report.get("valid_instance_type") is False:
        notes.append(str(report.get("recommendation") or f"{instance_type} has no Capacity Blocks"))
    refused = {
        str(probe.get("region")): f"{probe.get('error_code')}: {probe.get('error')}"
        for probe in report.get("rejected_probes") or []
    }
    earliest = earliest_blocks(report.get("offerings") or [])
    return BlockSearch(duration, earliest, refused, tuple(notes))


def _round(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


@dataclass(frozen=True)
class Option:
    """Running the job in one Region: what it moves, what it costs, and when it can start."""

    region: str
    #: The Region holds a copy of every input, so nothing moves.
    holds_data: bool
    gb_to_move: float = 0.0
    transfer_usd: float | None = 0.0
    #: The copy's S3 Standard storage for the length of the job.
    copy_storage_usd: float | None = 0.0
    #: :data:`COMPUTE_ON_DEMAND`, :data:`COMPUTE_CAPACITY_BLOCK` or :data:`COMPUTE_NOT_PRICED`.
    compute_basis: str = COMPUTE_NOT_PRICED
    compute_usd: float | None = None
    #: :data:`WAIT_GIVEN`, :data:`WAIT_NOW`, :data:`WAIT_CAPACITY_BLOCK` or :data:`WAIT_UNKNOWN`.
    wait_basis: str = WAIT_UNKNOWN
    wait_days: float | None = None
    #: Days until the job can start: the wait, or the copy when it ends later.
    start_days: float | None = None
    waiting_usd: float | None = None
    total_usd: float | None = None
    #: Against staying, for a Region that does not hold the data (:data:`BREAK_EVEN_DAYS`).
    break_even: str | None = None
    break_even_days: float | None = None
    #: The Capacity Block the wait and the compute come from.
    capacity_block: Mapping[str, Any] | None = None
    #: Why a cost or the wait is unknown in this Region.
    notes: tuple[str, ...] = ()

    @property
    def moving_usd(self) -> float | None:
        """The transfer plus the copy's storage; ``None`` when either is unknown."""
        if self.transfer_usd is None or self.copy_storage_usd is None:
            return None
        return self.transfer_usd + self.copy_storage_usd

    @property
    def compute_part(self) -> float | None:
        """The compute cost a total counts: 0 when not priced, ``None`` when unknown."""
        return 0.0 if self.compute_basis == COMPUTE_NOT_PRICED else self.compute_usd

    def to_dict(self) -> dict[str, Any]:
        """The option as the ``-o json`` document's ``options`` list reports it."""
        return {
            "region": self.region,
            "holds_data": self.holds_data,
            "gb_to_move": round(self.gb_to_move, 3),
            "transfer_usd": _round(self.transfer_usd),
            "copy_storage_usd": _round(self.copy_storage_usd),
            "moving_usd": _round(self.moving_usd),
            "compute_basis": self.compute_basis,
            "compute_usd": _round(self.compute_usd),
            "wait_basis": self.wait_basis,
            "wait_days": _round(self.wait_days, 3),
            "start_days": _round(self.start_days, 3),
            "waiting_usd": _round(self.waiting_usd),
            "total_usd": _round(self.total_usd),
            "break_even": self.break_even,
            "break_even_days": _round(self.break_even_days, 3),
            "capacity_block": None if self.capacity_block is None else dict(self.capacity_block),
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class StayOrMove:
    """The comparison: the job, what a day of waiting costs, and each Region's option.

    ``stay_region`` is the Region holding the data the moves are compared
    with (``None`` when no Region holds every input). ``recommendation`` is
    ``stay`` or ``move``, the option with the lowest total; it is ``None``
    when staying's total is unknown, as it is without a wait for capacity.
    """

    inputs: tuple[DataInput, ...]
    size_gb: float
    size_is_lower_bound: bool
    instance_type: str | None
    instance_count: int
    hours: float
    after_job: str
    delay_per_day_usd: float
    #: What a day of waiting costs in storage (0 with ``keep``); ``None`` when a price is unknown.
    hold_per_day_usd: float | None
    copy_days: float
    #: ``given`` (``--wait-days``), ``capacity_blocks``, or ``None`` when no wait is known.
    wait_source: str | None
    options: tuple[Option, ...]
    stay_region: str | None
    recommendation: str | None
    recommended_region: str | None
    notes: tuple[str, ...] = ()
    block_duration_hours: int | None = None
    #: Regions left out of the comparison, each with why (the data movement check).
    ineligible_regions: tuple[Mapping[str, str], ...] = ()

    @property
    def waiting_per_day_usd(self) -> float | None:
        """What a day of waiting costs: the delay plus the storage it holds."""
        if self.hold_per_day_usd is None:
            return None
        return self.delay_per_day_usd + self.hold_per_day_usd

    def option(self, region: str | None) -> Option | None:
        """The option of ``region``, or ``None``."""
        return next((option for option in self.options if option.region == region), None)

    def to_dict(self) -> dict[str, Any]:
        """The comparison as ``-o json`` prints it."""
        document: dict[str, Any] = {
            "inputs": [item.to_dict() for item in self.inputs],
            "size_gb": round(self.size_gb, 3),
            "size_is_lower_bound": self.size_is_lower_bound,
            "instance_type": self.instance_type,
            "instance_count": self.instance_count,
            "hours": self.hours,
            "after_job": self.after_job,
            "delay_cost_per_day_usd": self.delay_per_day_usd,
            "hold_cost_per_day_usd": _round(self.hold_per_day_usd),
            "waiting_cost_per_day_usd": _round(self.waiting_per_day_usd),
            "copy_days": self.copy_days,
            "wait_source": self.wait_source,
            "capacity_block_duration_hours": self.block_duration_hours,
            "stay_region": self.stay_region,
            "recommendation": self.recommendation,
            "recommended_region": self.recommended_region,
            "options": [option.to_dict() for option in self.options],
            "notes": list(self.notes),
        }
        if self.ineligible_regions:
            document["ineligible_regions"] = [dict(entry) for entry in self.ineligible_regions]
        return document


def data_regions(inputs: Sequence[DataInput]) -> list[str]:
    """The Regions holding a copy of every input, sorted: where the job runs without moving data."""
    if not inputs:
        return []
    common = set(inputs[0].locations)
    for item in inputs[1:]:
        common &= set(item.locations)
    return sorted(common)


def check_inputs(inputs: Sequence[DataInput]) -> None:
    """Refuse inputs the comparison cannot price: none, or one whose Region or size is unknown.

    Raises ``ValueError`` saying what could not be read.
    """
    if not inputs:
        raise ValueError("Name the job's input data with --data or --dataset")
    for item in inputs:
        if item.locations and item.size_gb is not None:
            continue
        what = "Region" if not item.locations else "size"
        why = "; ".join(note.removesuffix("; not weighed") for note in item.notes)
        hint = "" if not item.locations else "; pass --data-size-gb to give it"
        raise ValueError(f"{why or f'{item.uri}: {what} unknown'}{hint}")


def _check_arguments(
    instance_count: int,
    hours: float,
    wait_days: float | None,
    block_search: BlockSearch | None,
    delay_per_day: float,
    copy_days: float,
    after_job: str,
) -> None:
    """Raise ``ValueError`` for an argument the comparison cannot use."""
    if instance_count < 1:
        raise ValueError(f"The instance count must be 1 or more, not {instance_count}")
    if hours <= 0:
        raise ValueError(f"The job must run for more than 0 hours, not {hours}")
    if min(delay_per_day, copy_days, 0.0 if wait_days is None else wait_days) < 0:
        raise ValueError("A wait, a copy time or a delay cost cannot be negative")
    if wait_days is not None and block_search is not None:
        raise ValueError("Give the wait or search Capacity Blocks for it, not both")
    if after_job not in AFTER_JOB_CHOICES:
        raise ValueError(f"After the job the data is one of {', '.join(AFTER_JOB_CHOICES)}")


def _hold_per_day(
    inputs: Sequence[DataInput], after_job: str, storage: StoragePriceList | None
) -> float | None:
    """What a day of waiting costs in storage: the inputs held in S3 Standard a day longer.

    Each input counts once, in the first Region holding it, at S3 Standard
    less what it costs after the job (Deep Archive, or nothing once deleted).
    ``None`` when a price is unknown.
    """
    if after_job == AFTER_JOB_KEEP:
        return 0.0
    if storage is None:
        return None
    total = 0.0
    for item in inputs:
        region = item.locations[0]
        standard = storage.standard(region)
        after = storage.deep_archive(region) if after_job == AFTER_JOB_ARCHIVE else 0.0
        if standard is None or after is None:
            return None
        total += (item.size_gb or 0.0) * max(0.0, standard - after) / DAYS_PER_MONTH
    return total


def _copy_storage(
    gb: float, region: str, hours: float, storage: StoragePriceList | None
) -> float | None:
    """The copy's S3 Standard storage in ``region`` for a job of ``hours``; 0 for no copy."""
    if gb <= 0:
        return 0.0
    price = storage.standard(region) if storage is not None else None
    return None if price is None else gb * price * hours / HOURS_PER_MONTH


@dataclass(frozen=True)
class _Terms:
    """What every option of one comparison shares."""

    homes: frozenset[str]
    instance_type: str | None
    instance_count: int
    hours: float
    wait_days: float | None
    block_search: BlockSearch | None
    copy_days: float
    per_day: float | None
    storage: StoragePriceList | None
    hourly_price: HourlyPrice | None
    now: datetime


def _block_compute_and_wait(
    region: str, search: BlockSearch, now: datetime
) -> tuple[float | None, float | None, Mapping[str, Any] | None, str | None]:
    """The compute fee and wait of the Region's earliest Capacity Block, and why one is unknown."""
    offering = search.earliest.get(region)
    if offering is None:
        refused = search.refused.get(region)
        if refused:
            return None, None, None, f"EC2 searched no Capacity Blocks in {region} ({refused})"
        return None, None, None, f"no Capacity Block for the job in {region} in EC2's search window"
    start = _parse_time(offering.get("start_date")) or now
    wait = max(0.0, (start - now).total_seconds() / _SECONDS_PER_DAY)
    fee = offering.get("upfront_fee_usd")
    if not isinstance(fee, int | float):
        return None, wait, offering, f"the Capacity Block in {region} has no upfront fee"
    return float(fee), wait, offering, None


def _option(region: str, row: RegionTransfer, terms: _Terms) -> Option:
    """Running the job in ``region``, before its break-even against staying is known."""
    holds = region in terms.homes
    notes: list[str] = []
    block: Mapping[str, Any] | None = None
    compute: float | None
    wait: float | None
    if terms.block_search is not None:
        compute_basis, wait_basis = COMPUTE_CAPACITY_BLOCK, WAIT_CAPACITY_BLOCK
        compute, wait, block, why = _block_compute_and_wait(region, terms.block_search, terms.now)
        if why:
            notes.append(why)
        if wait is None:
            wait_basis = WAIT_UNKNOWN
    else:
        compute_basis, compute = COMPUTE_NOT_PRICED, None
        if terms.instance_type and terms.hourly_price is not None:
            compute_basis = COMPUTE_ON_DEMAND
            price = terms.hourly_price(terms.instance_type, region)
            if price is None:
                notes.append(f"the On-Demand price of {terms.instance_type} in {region} is unknown")
            else:
                compute = price * terms.instance_count * terms.hours
        if not holds:
            wait_basis, wait = WAIT_NOW, 0.0
        elif terms.wait_days is not None:
            wait_basis, wait = WAIT_GIVEN, terms.wait_days
        else:
            wait_basis, wait = WAIT_UNKNOWN, None
    start = None if wait is None else (wait if holds else max(wait, terms.copy_days))
    option = Option(
        region=region,
        holds_data=holds,
        gb_to_move=0.0 if holds else row.gb_to_move,
        transfer_usd=0.0 if holds else row.estimated_usd,
        copy_storage_usd=(
            0.0 if holds else _copy_storage(row.gb_to_move, region, terms.hours, terms.storage)
        ),
        compute_basis=compute_basis,
        compute_usd=compute,
        wait_basis=wait_basis,
        wait_days=wait,
        start_days=start,
        waiting_usd=None if start is None or terms.per_day is None else start * terms.per_day,
        capacity_block=block,
        notes=tuple(notes),
    )
    parts = (option.moving_usd, option.compute_part, option.waiting_usd)
    total = None if None in parts else sum(part or 0.0 for part in parts)
    return replace(option, total_usd=total)


def _break_even(move: Option, stay: Option, per_day: float | None) -> tuple[str, float | None]:
    """How ``move`` compares with ``stay`` as the wait where the data is grows.

    Staying costs ``stay compute + wait x per_day``, moving costs ``moving +
    move compute + start x per_day``; the break-even is the wait at which the
    two are equal (see :data:`BREAK_EVEN_DAYS` for the other answers).
    """
    moving, start = move.moving_usd, move.start_days
    move_compute, stay_compute = move.compute_part, stay.compute_part
    if per_day is None or moving is None or start is None:
        return BREAK_EVEN_UNKNOWN, None
    if move_compute is None or stay_compute is None:
        return BREAK_EVEN_UNKNOWN, None
    extra = moving + move_compute - stay_compute
    if per_day > 0:
        days = start + extra / per_day
        return (BREAK_EVEN_DAYS, days) if days >= 0 else (BREAK_EVEN_NEVER, None)
    if extra > 0:
        return BREAK_EVEN_ANY_WAIT, None
    if extra < 0:
        return BREAK_EVEN_NEVER, None
    return BREAK_EVEN_DAYS, start


def _with_break_even(move: Option, stay: Option, per_day: float | None) -> Option:
    kind, days = _break_even(move, stay, per_day)
    return replace(move, break_even=kind, break_even_days=days)


def _stay_option(options: Sequence[Option]) -> Option | None:
    """The Region holding the data that moves are compared with: the cheapest, then the soonest."""
    holding = [option for option in options if option.holds_data]
    if not holding:
        return None
    return min(
        holding,
        key=lambda option: (
            option.total_usd is None,
            round(option.total_usd or 0.0, 2),
            option.start_days is None,
            option.start_days or 0.0,
            option.region,
        ),
    )


def _recommended(options: Sequence[Option], stay: Option | None) -> Option | None:
    """The option with the lowest total; on a tie the one holding the data, then the sooner start.

    ``None`` when staying's total is unknown, or no total is known.
    """
    if stay is not None and stay.total_usd is None:
        return None
    known = [option for option in options if option.total_usd is not None]
    if not known:
        return None
    return min(
        known,
        key=lambda option: (
            round(option.total_usd or 0.0, 2),
            not option.holds_data,
            option.start_days or 0.0,
            option.region,
        ),
    )


def _notes(
    inputs: Sequence[DataInput],
    options: Sequence[Option],
    terms: _Terms,
    stay: Option | None,
    price_notes: Sequence[str],
) -> list[str]:
    """What the comparison could not read or assumed, each note once."""
    notes = [note.removesuffix("; not weighed") for item in inputs for note in item.notes]
    notes += [note for option in options for note in option.notes]
    notes += terms.block_search.notes if terms.block_search is not None else ()
    notes += price_notes
    moves = [option for option in options if not option.holds_data]
    if stay is None:
        notes.append("No Region holds every input, so every option moves data")
    elif not moves:
        notes.append("Every Region compared holds the data: name another with --region")
    if terms.block_search is None and moves:
        notes.append(
            "Regions that do not hold the data are taken to have capacity now: check them with "
            "gco capacity check or recommend-region"
        )
    if stay is not None and stay.wait_basis == WAIT_UNKNOWN and terms.block_search is None:
        notes.append(
            f"The wait for capacity in {stay.region} is unknown: give it with --wait-days (such "
            "as when a future-dated On-Demand Capacity Reservation would start) or search "
            "--capacity-blocks for a recommendation"
        )
    if terms.per_day == 0 and moves:
        notes.append(
            "Nothing prices the wait (no --delay-cost-per-day, and the data stays in S3 "
            "Standard), so waiting costs nothing here"
        )
    if terms.instance_type is None:
        notes.append("No --instance-type: compute is taken to cost the same everywhere")
    return list(dict.fromkeys(notes))


def plan_stay_or_move(
    inputs: Sequence[DataInput],
    regions: Iterable[str],
    *,
    instance_type: str | None = None,
    instance_count: int = 1,
    hours: float = 24.0,
    wait_days: float | None = None,
    block_search: BlockSearch | None = None,
    delay_per_day: float = 0.0,
    copy_days: float = 0.0,
    after_job: str = AFTER_JOB_KEEP,
    transfer_prices: TransferPriceList | None = None,
    storage_prices: StoragePriceList | None = None,
    hourly_price: HourlyPrice | None = None,
    now: datetime | None = None,
    ineligible_regions: Sequence[Mapping[str, str]] = (),
) -> StayOrMove:
    """Price the job in each of ``regions`` and in every Region holding all of its data.

    ``wait_days`` is the wait for capacity in the Regions holding the data;
    the other Regions are taken to have capacity now. ``block_search``
    instead takes every Region's wait and compute from its earliest Capacity
    Block. ``hourly_price`` prices ``instance_type`` On-Demand; without both,
    the compute is left out. Waits are counted from ``now``. The Regions of
    ``ineligible_regions`` (never one holding every input) are not compared and
    are reported as given.

    Raises ``ValueError`` for inputs it cannot price (:func:`check_inputs`)
    or an argument out of range.
    """
    check_inputs(inputs)
    _check_arguments(
        instance_count, hours, wait_days, block_search, delay_per_day, copy_days, after_job
    )
    homes = data_regions(inputs)
    refused = {entry["region"] for entry in ineligible_regions}
    compared = [region for region in dict.fromkeys([*homes, *regions]) if region not in refused]
    price_per_gb = transfer_prices.per_gb if transfer_prices is not None else None
    transfers = transfer_costs(inputs, compared, price_per_gb=price_per_gb)
    hold = _hold_per_day(inputs, after_job, storage_prices)
    terms = _Terms(
        homes=frozenset(homes),
        instance_type=instance_type,
        instance_count=instance_count,
        hours=hours,
        wait_days=wait_days,
        block_search=block_search,
        copy_days=copy_days,
        per_day=None if hold is None else delay_per_day + hold,
        storage=storage_prices,
        hourly_price=hourly_price,
        now=now or datetime.now(UTC),
    )
    options = [_option(region, transfers[region], terms) for region in compared]
    stay = _stay_option(options)
    if stay is not None:
        options = [
            option if option.holds_data else _with_break_even(option, stay, terms.per_day)
            for option in options
        ]
    best = _recommended(options, stay)
    price_notes = [
        *(transfer_prices.notes if transfer_prices is not None else []),
        *(storage_prices.notes if storage_prices is not None else []),
    ]
    wait_source = None
    if block_search is not None:
        wait_source = "capacity_blocks"
    elif wait_days is not None:
        wait_source = "given"
    return StayOrMove(
        inputs=tuple(inputs),
        size_gb=sum(item.size_gb or 0.0 for item in inputs),
        size_is_lower_bound=any(item.size_is_lower_bound for item in inputs),
        instance_type=instance_type,
        instance_count=instance_count,
        hours=hours,
        after_job=after_job,
        delay_per_day_usd=delay_per_day,
        hold_per_day_usd=hold,
        copy_days=copy_days,
        wait_source=wait_source,
        options=tuple(options),
        stay_region=None if stay is None else stay.region,
        recommendation=None if best is None else ("stay" if best.holds_data else "move"),
        recommended_region=None if best is None else best.region,
        notes=tuple(_notes(inputs, options, terms, stay, price_notes)),
        block_duration_hours=None if block_search is None else block_search.duration_hours,
        ineligible_regions=tuple(ineligible_regions),
    )


def format_days(days: float) -> str:
    """``now``, ``5 hours``, ``1 day``, ``2.5 days`` or ``12 days``."""
    if days <= 0:
        return "now"
    if days < 1:
        hours = max(1, round(days * 24))
        return f"{hours} hour{'' if hours == 1 else 's'}"
    text = f"{days:,.1f}".removesuffix(".0")
    return f"{text} day{'' if text == '1' else 's'}"


def _usd(value: float | None) -> str:
    return "?" if value is None else format_usd(value)


def _starts(option: Option, copy_days: float) -> str:
    """When the option's job can start, and what decides it."""
    if option.start_days is None:
        return "unknown"
    when = format_days(option.start_days)
    if not option.holds_data and copy_days > (option.wait_days or 0.0):
        return f"{when} (the copy)"
    if option.wait_basis == WAIT_GIVEN:
        return f"{when} (given)"
    if option.wait_basis == WAIT_CAPACITY_BLOCK:
        return f"{when} (Capacity Block)"
    return when


def _data_line(plan: StayOrMove) -> str:
    amount = ("at least " if plan.size_is_lower_bound else "") + format_gb(plan.size_gb)
    homes = [option.region for option in plan.options if option.holds_data]
    where = " and ".join(homes) if homes else "several Regions, none holding all of it"
    uris = ", ".join(item.uri for item in plan.inputs)
    return f"Input data: {amount} in {where} ({uris})"


def _job_line(plan: StayOrMove) -> str:
    if plan.hours >= 24:
        length = format_days(plan.hours / 24)
    else:
        length = f"{plan.hours:g} hour{'' if plan.hours == 1 else 's'}"
    if plan.instance_type is None:
        return f"Job: {length}, compute not priced"
    job = f"Job: {plan.instance_count} x {plan.instance_type} for {length}"
    if plan.block_duration_hours is not None:
        job += f", as a {format_days(plan.block_duration_hours / 24)} Capacity Block"
    return job


def _waiting_line(plan: StayOrMove) -> str:
    after = _AFTER_JOB_WORDS[plan.after_job]
    per_day = plan.waiting_per_day_usd
    if per_day is None:
        return (
            f"A day of waiting costs an unknown amount: a storage price is unknown (data {after})"
        )
    return (
        f"A day of waiting costs {format_usd(per_day)}: {format_usd(plan.delay_per_day_usd)} "
        f"of delay and {format_usd(plan.hold_per_day_usd or 0.0)} of storage (data {after})"
    )


def _break_even_line(option: Option, stay: str) -> str:
    """One move's break-even against staying, as a sentence."""
    move, here = f"moving to {option.region}", f"capacity in {stay}"
    if option.break_even == BREAK_EVEN_DAYS and option.break_even_days is not None:
        if option.break_even_days <= 0:
            return f"Staying in {stay} costs no more than {move} only if {here} is there now."
        within = format_days(option.break_even_days)
        return f"Staying in {stay} costs no more than {move} if {here} comes within {within}."
    if option.break_even == BREAK_EVEN_ANY_WAIT:
        return f"Staying in {stay} costs less than {move} however long {here} takes."
    if option.break_even == BREAK_EVEN_NEVER:
        return (
            f"Moving to {option.region} costs less than staying in {stay} even if {here} "
            "is there now."
        )
    return (
        f"Staying in {stay} or {move}: the break-even is unknown, since a price or a wait it "
        "needs is unknown."
    )


def _no_recommendation(plan: StayOrMove, stay: Option | None) -> str:
    """Why there is no recommendation, and the cheapest move that has a total."""
    if stay is None:
        return "Recommendation: none, no option's total is known."
    if stay.wait_basis == WAIT_UNKNOWN and plan.wait_source == "capacity_blocks":
        why = f"no Capacity Block for the job was found in {stay.region}"
    elif stay.wait_basis == WAIT_UNKNOWN:
        why = f"the wait in {stay.region} is not known"
    else:
        why = f"staying in {stay.region} cannot be priced"
    line = f"Recommendation: none, since {why}"
    moves = [o for o in plan.options if not o.holds_data and o.total_usd is not None]
    if moves:
        cheapest = min(moves, key=lambda option: (option.total_usd or 0.0, option.region))
        when = format_days(cheapest.start_days or 0.0)
        line += (
            f"; the cheapest move is to {cheapest.region}, at {_usd(cheapest.total_usd)}, "
            f"starting {when if when == 'now' else 'in ' + when}"
        )
    known = any(
        o.break_even in (BREAK_EVEN_DAYS, BREAK_EVEN_ANY_WAIT, BREAK_EVEN_NEVER)
        for o in plan.options
    )
    if known and stay.wait_basis == WAIT_UNKNOWN:
        line += "; the break-even waits above say how long a wait still favours staying"
    return line + "."


def _recommendation_line(plan: StayOrMove) -> str:
    best = plan.option(plan.recommended_region)
    stay = plan.option(plan.stay_region)
    if best is None:
        return _no_recommendation(plan, stay)
    total = _usd(best.total_usd)
    if stay is None:
        return f"Recommendation: {best.region}, the cheapest of the Regions compared at {total}."
    if best is stay:
        moves = [o for o in plan.options if not o.holds_data and o.total_usd is not None]
        if not moves:
            return f"Recommendation: stay in {best.region}, at {total}."
        cheapest = min(moves, key=lambda option: option.total_usd or 0.0)
        return (
            f"Recommendation: stay in {best.region}, at {total} against "
            f"{_usd(cheapest.total_usd)} for moving to {cheapest.region}."
        )
    return (
        f"Recommendation: move to {best.region}, at {total} against {_usd(stay.total_usd)} "
        f"for waiting {format_days(stay.start_days or 0.0)} in {stay.region}."
    )


def report_lines(plan: StayOrMove) -> list[str]:
    """The comparison as the table output prints it."""
    lines = [_data_line(plan), _job_line(plan), _waiting_line(plan), ""]
    lines.append(
        f"  {'REGION':<15} {'MOVES':<11} {'MOVING':>12} {'COMPUTE':>13}  "
        f"{'STARTS IN':<26} {'WAITING':>12} {'TOTAL':>13}"
    )
    for option in plan.options:
        moved = "nothing" if option.holds_data else format_gb(option.gb_to_move)
        compute = "-" if option.compute_basis == COMPUTE_NOT_PRICED else _usd(option.compute_usd)
        lines.append(
            f"  {option.region:<15} {moved:<11} {_usd(option.moving_usd):>12} {compute:>13}  "
            f"{_starts(option, plan.copy_days):<26} {_usd(option.waiting_usd):>12} "
            f"{_usd(option.total_usd):>13}"
        )
    if plan.stay_region is not None:
        moves = [option for option in plan.options if not option.holds_data]
        if moves:
            lines.append("")
            lines.extend(_break_even_line(option, plan.stay_region) for option in moves)
    lines.append(_recommendation_line(plan))
    lines.extend(
        f"Not compared: {entry['region']} ({entry['reason']})" for entry in plan.ineligible_regions
    )
    lines.extend(f"Note: {note}" for note in plan.notes)
    return lines
