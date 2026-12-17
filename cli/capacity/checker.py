"""
EC2 capacity checker using real AWS signals.

This is the core capacity intelligence module. It queries multiple AWS APIs to
build a picture of GPU/accelerator availability in a region, and manages
reserved capacity end to end: On-Demand Capacity Reservations (ODCRs) and
Capacity Blocks. Every query takes the region it should ask; the multi-region
sweeps (``find_capacity_reservations``, ``find_capacity_blocks``,
``check_reservation_availability``) fan out across regions in parallel
themselves. ``MultiRegionCapacityChecker`` in multi_region.py reuses one
instance, one region after another, for the instance-specific signals in its
weighted region scoring.

Data Sources:
    - EC2 GetSpotPlacementScores: likelihood of getting spot capacity (1-10 score)
    - EC2 DescribeSpotPriceHistory: current and historical spot prices (7-day
      window unless a caller asks for another)
    - AWS Price List GetProducts: Linux on-demand prices (through us-east-1)
    - EC2 DescribeInstanceTypes: full compute characteristics — vCPU/cores/threads,
      memory, every accelerator class, EFA and network limits, local NVMe and EBS,
      placement-group support, purchase options, platform capabilities
    - EC2 DescribeInstanceTypeOfferings and DescribeAvailabilityZones: which
      instance types a region offers, and in how many of its AZs
    - EC2 DescribeCapacityBlockOfferings: purchasable Capacity Blocks for ML workloads
    - EC2 DescribeCapacityReservations: existing ODCRs and their free capacity
    - EC2 PurchaseCapacityBlock, CreateCapacityReservation, CancelCapacityReservation:
      the explicit, opt-in actions that spend money or release capacity

Key Classes:
    CapacityChecker: Main class. Instantiated with an optional GCOConfig; each
    method takes the region (or regions) to query.
        - estimate_capacity(instance_type, region) → list[CapacityEstimate]
        - get_spot_price_history(instance_type, region) → list[SpotPriceInfo]
        - get_instance_info(instance_type, region) → InstanceTypeInfo | None
        - list_capacity_block_offerings(region, instance_type, ...) → list[dict]
        - find_capacity_reservations(...) / find_capacity_blocks(...) → one
          ranked report across the given regions (default: deployed regions)

Output Models (defined in models.py):
    - CapacityEstimate: availability, confidence, wait estimate, hourly price,
      and a recommendation for one capacity type (spot or on-demand)
    - SpotPriceInfo: one AZ's current spot price with its average, min, max,
      and stability over the window it records in ``window_days``
    - InstanceTypeInfo: every compute characteristic EC2 reports for a type

Instance-type characteristics are always resolved live. A checked-in
GPU_INSTANCE_SPECS table used to short-circuit DescribeInstanceTypes here; it was
removed because a hand-maintained catalog hid new accelerator families until
someone edited it, and a stale number fed straight into NodePool sizing and
capacity scoring. The trade is one EC2 call per lookup, and that lookups now
require credentials and a region that offers the type.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import logging
import math
import re
import statistics
import sys
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from cli.config import GCOConfig, get_config
from gco.aws_client_config import capacity_block_search_config
from gco.ec2_accelerators import gpu_entries
from gco.services.structured_logging import sanitize_log_value

from . import blocks
from .data_locality import DEFAULT_DATA_WEIGHT, DataInput
from .models import (
    CapacityCheckError,
    CapacityEstimate,
    InstanceTypeInfo,
    SpotPriceInfo,
    instance_type_info_from_ec2,
)

logger = logging.getLogger(__name__)


class SpotPlacementConfigLimitError(Exception):
    """GetSpotPlacementScores refused the request with ``MaxConfigLimitExceeded``.

    The account has asked about too many distinct Spot placement
    configurations in the rolling 24-hour window. This is a refusal, not a
    capacity signal: it must never be collapsed into an empty score mapping,
    which callers could mistake for "this instance type has no capacity
    data". Callers degrade to non-SPS signals and say the score was
    unavailable.
    """


# The On-Demand estimate reads this many hours of the capacity history for
# the launch outcomes the poller records from the account's CloudTrail
# CreateFleet events, and gives a verdict they decide this confidence.
LAUNCH_OUTCOME_HOURS = 2
LAUNCH_OUTCOME_CONFIDENCE = 0.85


# Checkout-relative location of the pool catalog module, used when a plain
# ``import scripts`` fails because the repository root is not on sys.path
# (the installed ``gco`` console entrypoint). Patchable in tests.
_POOL_CATALOG_PATH = Path(__file__).resolve().parents[2] / "scripts" / "accelerator_catalog.py"


@functools.cache
def _pool_catalog_lookup() -> Any | None:
    """Return ``scripts.accelerator_catalog.pool_for_instance_type`` or ``None``.

    The pool catalog lives beside the repository's maintenance tooling, not in
    the installed ``cli``/``gco`` packages. Two situations need handling:

    - The ``gco`` console entrypoint does not put the repository root on
      ``sys.path``, so a plain ``import scripts`` fails even when running from
      a checkout. The catalog module is self-contained (stdlib + PyYAML), so
      load it directly from the file that sits two levels above this package.
    - An installed wheel outside a checkout has no ``scripts/`` directory at
      all; return ``None`` and let callers treat every type as unpooled
      rather than issue a known-invalid single-type request.

    Cached because the catalog is static for the life of the process and the
    lookup runs on every capacity check.
    """
    try:
        from scripts.accelerator_catalog import pool_for_instance_type

        return pool_for_instance_type
    except ImportError:
        pass
    catalog_path = _POOL_CATALOG_PATH
    if not catalog_path.is_file():
        return None
    module_name = "_gco_pool_catalog"
    try:
        spec = importlib.util.spec_from_file_location(module_name, catalog_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        # dataclass creation resolves cls.__module__ through sys.modules, so
        # the module must be registered before its body executes.
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(module_name, None)
            raise
        return module.pool_for_instance_type
    except Exception as exc:
        logger.debug("failed to load the instance pool catalog from %s: %s", catalog_path, exc)
        return None


# DescribeCapacityBlockOfferings error codes that mean the Capacity Block API is
# not available in the Region at all (it returns ``InvalidAction`` in eu-west-1,
# for example): expected, and handled quietly as "no offerings here".
_CB_UNSUPPORTED_ERROR_CODES = frozenset({"Unsupported", "UnsupportedOperation", "InvalidAction"})

# EC2 reports "this instance type has no Capacity Blocks in this Region" as
# ``InvalidParameterValue`` too ("The instance type 'm5.large' is not supported
# for Capacity Blocks in 'us-east-1'"), recognizable only by this phrase. That
# one is as expected as the codes above. Every other ``InvalidParameterValue``
# or ``InvalidParameterCombination`` is EC2 refusing the request itself: an
# invalid duration or instance count, or a start/end window the service cannot
# serve. Those used to be swallowed with the expected codes, and the caller was
# then told there were no offerings and to try a wider window.
_CB_UNSUPPORTED_TYPE_PHRASE = "not supported for Capacity Blocks"
_CB_REQUEST_ERROR_CODES = frozenset({"InvalidParameterValue", "InvalidParameterCombination"})


class CapacityBlockSearchError(CapacityCheckError):
    """A ``DescribeCapacityBlockOfferings`` probe that searched nothing.

    Never to be reported as "no offerings". ``error_code`` and ``message`` are
    EC2's (or the failure's type and text); ``region`` and ``duration_hours``
    identify the probe. :class:`CapacityBlockRequestError` is EC2 refusing the
    request's parameters, :class:`CapacityBlockLookupError` any other failure.
    """

    def __init__(
        self, summary: str, region: str, duration_hours: int, error_code: str, message: str
    ) -> None:
        super().__init__(summary)
        self.region = region
        self.duration_hours = duration_hours
        self.error_code = error_code
        self.message = message

    def as_probe(self) -> dict[str, Any]:
        """The ``rejected_probes`` / per-Region ``errors`` row for this probe."""
        return {
            "region": self.region,
            "duration_hours": self.duration_hours,
            "error_code": self.error_code,
            "error": self.message,
        }


class CapacityBlockRequestError(CapacityBlockSearchError):
    """EC2 rejected the parameters of a ``DescribeCapacityBlockOfferings`` call.

    Nothing was searched, so this must not be reported as "no offerings".
    ``error_code`` and ``message`` are EC2's; ``region`` and ``duration_hours``
    identify the probe that was refused.
    """

    def __init__(self, region: str, duration_hours: int, error_code: str, message: str) -> None:
        super().__init__(
            f"EC2 rejected the Capacity Block search in {region} ({error_code}): {message}",
            region,
            duration_hours,
            error_code,
            message,
        )


class CapacityBlockLookupError(CapacityBlockSearchError):
    """A ``DescribeCapacityBlockOfferings`` call failed for a reason other than its parameters.

    A denied permission (``UnauthorizedOperation``), throttling past the
    adaptive retry budget, an internal error or a failed connection. These
    used to be logged and answered with an empty list, so a search that never
    ran read as "no offerings; try a wider date range".
    """

    def __init__(self, region: str, duration_hours: int, error_code: str, message: str) -> None:
        super().__init__(
            f"The Capacity Block search in {region} failed ({error_code}): {message}",
            region,
            duration_hours,
            error_code,
            message,
        )


def _classify_capacity_block_error(error: ClientError) -> str:
    """Sort a DescribeCapacityBlockOfferings ``ClientError`` into one of three kinds.

    ``"unsupported"``: the Region or instance type has no Capacity Blocks
    (expected, quiet). ``"request"``: EC2 refused the request's parameters.
    ``"other"``: anything else (throttling past the retry budget, a denied
    permission, an internal error).
    """
    details = error.response.get("Error", {})
    code = str(details.get("Code", ""))
    if code in _CB_UNSUPPORTED_ERROR_CODES:
        return "unsupported"
    if code in _CB_REQUEST_ERROR_CODES:
        if _CB_UNSUPPORTED_TYPE_PHRASE in str(details.get("Message", "")):
            return "unsupported"
        return "request"
    return "other"


# EC2 names the latest EndDateRange it accepts when it refuses a longer window,
# live (us-east-1, 2026-10-30 22:09Z): "The end date is not valid. End date must
# not be later than Sun Nov 08 22:09:44 UTC 2026. Specify a new end date and try
# again." The bound sat nine days out; StartDateRange had to fall within two.
_CB_END_DATE_LIMIT = re.compile(
    r"End date must not be later than "
    r"(?P<date>[A-Z][a-z]{2} [A-Z][a-z]{2} \d{2} \d{2}:\d{2}:\d{2} UTC \d{4})"
)
_CB_END_DATE_LIMIT_FORMAT = "%a %b %d %H:%M:%S UTC %Y"


def _latest_accepted_end_date(error: ClientError) -> datetime | None:
    """The latest ``EndDateRange`` EC2 said it accepts, or ``None`` if it named none."""
    message = str(error.response.get("Error", {}).get("Message", ""))
    match = _CB_END_DATE_LIMIT.search(message)
    if match is None:
        return None
    return datetime.strptime(match.group("date"), _CB_END_DATE_LIMIT_FORMAT).replace(tzinfo=UTC)


def _summarize_rejections(rejected: list[dict[str, Any]], *, max_probes: int = 4) -> str:
    """One clause per distinct EC2 rejection, naming the probes it refused."""
    parts = []
    for group in blocks.group_rejections(rejected):
        probes = group["probes"]
        shown = ", ".join(probes[:max_probes])
        if len(probes) > max_probes:
            shown += f", +{len(probes) - max_probes} more"
        parts.append(f"{group['error_code']}: {group['error']} [{shown}]")
    return " | ".join(parts)


# What EC2's DryRun proves for the three capacity actions: that the request is
# well-formed and the caller holds the permission. It does not look up the
# offering or reservation named in the request, and it does not check capacity.
# Verified against EC2: PurchaseCapacityBlock and CancelCapacityReservation
# answer DryRunOperation for well-formed ids that do not exist, and
# CreateCapacityReservation answers it for an Availability Zone that does not
# exist. The messages say exactly that so a passed dry run is not read as
# "the offering is there and purchasable".
_PURCHASE_DRY_RUN_PASSED = (
    "Dry run passed: the request is well-formed and you are authorized to purchase. "
    "EC2 did not check that the offering exists or is still for sale; only the "
    "purchase does."
)
_CREATE_DRY_RUN_PASSED = (
    "Dry run passed: the request is well-formed and you are authorized to create it. "
    "EC2 did not check the Availability Zone or whether capacity is available; only "
    "the real request does."
)
_CANCEL_DRY_RUN_PASSED = (
    "Dry run passed: you are authorized to cancel reservations. EC2 did not check "
    "that this reservation exists; only the real request does."
)

# Adaptive retries for DescribeCapacityBlockOfferings, which the
# find_capacity_blocks sweep can throttle (see capacity_block_search_config).
# Every offering client shares this one object.
_CB_RETRY_CONFIG = capacity_block_search_config()

# A conservative cap on the parallel fan-out so a wide Region sweep can't open
# an unbounded number of threads / sockets at once. Regions are searched in
# parallel; a Region's durations are asked one after another.
_MAX_SEARCH_WORKERS = 12


class _RegionSweep(NamedTuple):
    """One Region's durations as :meth:`CapacityChecker.find_capacity_blocks` asked them."""

    offerings: list[dict[str, Any]]
    #: The probes EC2 refused or that failed.
    errors: list[CapacityBlockSearchError]
    #: The longer durations not asked after EC2 refused a shorter one.
    not_asked: list[int]
    #: The probes EC2 answered, offerings or none.
    answered: int


def _region_error(region: str, error: Exception) -> dict[str, str]:
    """One Region's refused call, as the multi-Region reports list it."""
    if isinstance(error, ClientError):
        details = error.response.get("Error", {})
        return {
            "region": region,
            "error_code": str(details.get("Code") or "ClientError"),
            "error": str(details.get("Message") or error),
        }
    return {"region": region, "error_code": type(error).__name__, "error": str(error)}


def _raise_if_every_region_failed(
    what: str, regions: list[str], errors: list[dict[str, str]]
) -> None:
    """A sweep that no Region answered has no result to report; say why instead."""
    if regions and len(errors) == len(regions):
        reasons = "; ".join(f"{e['region']}: {e['error_code']}: {e['error']}" for e in errors)
        raise CapacityCheckError(f"EC2 refused the {what} in every Region ({reasons})")


def _time_weighted_mean_and_std(
    records: list[tuple[datetime, float]], start: datetime, end: datetime
) -> tuple[float, float]:
    """Mean and standard deviation of a price step series, weighted by time held.

    ``records`` are price changes, oldest first. Each price holds from its
    change (or from ``start``, for the change already in effect then) until
    the next change, and the newest until ``end``. A plain mean of the change
    points lets a burst of short-lived prices outweigh one that held for days.
    When no time elapses at all, every change counts equally.
    """
    weights: list[float] = []
    for index, (changed_at, _price) in enumerate(records):
        held_from = max(changed_at, start)
        held_until = records[index + 1][0] if index + 1 < len(records) else end
        weights.append(max((held_until - held_from).total_seconds(), 0.0))
    total = sum(weights)
    if total <= 0:
        weights = [1.0] * len(records)
        total = float(len(records))
    prices = [price for _changed_at, price in records]
    mean = sum(w * p for w, p in zip(weights, prices, strict=True)) / total
    variance = sum(w * (p - mean) ** 2 for w, p in zip(weights, prices, strict=True)) / total
    return mean, math.sqrt(variance)


def _instance_desc(instance_type: str, gpu_count: int, gpu_type: str, total_gpu_mem: float) -> str:
    """Build a human-readable instance description."""
    if gpu_count > 0 and gpu_type:
        mem_str = f", {total_gpu_mem:.0f}GB" if total_gpu_mem else ""
        return f"{instance_type} ({gpu_count}x {gpu_type}{mem_str})"
    return instance_type


def _offering_fee(offering: dict[str, Any]) -> float:
    """Sort key: an offering's upfront fee in USD, with missing fees sorting last."""
    fee = offering.get("upfront_fee_usd")
    if fee is None:
        fee = blocks.parse_upfront_fee(offering.get("upfront_fee"))
    return fee if fee is not None else float("inf")


class CapacityChecker:
    """
    Checks EC2 capacity availability using real AWS capacity signals.

    Uses:
    - Spot Placement Score API for spot capacity estimates
    - EC2 describe-instance-type-offerings for regional availability
    - Spot price history for pricing trends
    - On-demand pricing API
    """

    def __init__(self, config: GCOConfig | None = None):
        self.config = config or get_config()
        self._session = boto3.Session()
        # boto3.Session.client() is not thread-safe, and the capacity advisor
        # calls this checker from several threads at once; the clients it
        # returns are. Every client is created through _client() under this lock.
        self._client_lock = threading.Lock()
        self._pricing_cache: dict[str, Any] = {}
        self._offerings_cache: dict[str, set[str]] = {}
        # Instance descriptions are now always resolved from EC2, and callers
        # like _enrich_reservation_pricing ask per row. Memoize per
        # (type, region) so listing 50 reservations of one type stays one call.
        self._instance_info_cache: dict[tuple[str, str], InstanceTypeInfo | None] = {}

    def _client(self, service: str, **kwargs: Any) -> Any:
        """A client for ``service`` from this checker's session, created under the lock."""
        with self._client_lock:
            return self._session.client(service, **kwargs)

    def get_instance_info(
        self, instance_type: str, region: str | None = None
    ) -> InstanceTypeInfo | None:
        """Describe an instance type's compute characteristics from EC2.

        Always resolved live. There is no checked-in specification table behind
        this any more: the previous 25-entry GPU catalog short-circuited the API,
        so a new accelerator family stayed invisible until someone hand-edited
        it, and a wrong number propagated silently into NodePool sizing and
        capacity scores. Every field now comes from
        ``ec2:DescribeInstanceTypes`` via :func:`instance_type_info_from_ec2`.

        ``DescribeInstanceTypes`` is region-scoped and returns a type only where
        it is offered, so ``region`` matters. It defaults to the configured
        default region rather than a hardcoded one; a type that region does not
        offer returns ``None`` even though it may exist elsewhere. Use
        ``check_instance_available_in_region`` or ``recommend-region`` to find
        where a type is offered.

        Friendly aliases are normalized first (``p6-b200`` ->
        ``p6-b200.48xlarge``) so this agrees with the rest of the capacity
        surface.

        Returns ``None`` when the type is unknown, is not offered in the target
        region, or cannot be described. The distinction is logged; callers
        needing to tell those cases apart should use
        :meth:`validate_instance_type`.
        """
        canonical, _ = blocks.normalize_instance_type(instance_type)
        target_region = region or self.config.default_region

        try:
            ec2 = self._client("ec2", region_name=target_region)
            response = ec2.describe_instance_types(InstanceTypes=[canonical])
        except ClientError as e:
            logger.debug(
                "Failed to describe instance type %s in %s: %s",
                sanitize_log_value(canonical),
                target_region,
                e,
            )
            return None
        except Exception as e:
            logger.warning(
                "Unexpected error getting instance info for %s in %s: %s",
                sanitize_log_value(canonical),
                target_region,
                e,
            )
            return None

        records = response.get("InstanceTypes") or []
        if not records:
            logger.debug(
                "Instance type %s is not offered in %s (it may exist in another region)",
                sanitize_log_value(canonical),
                target_region,
            )
            return None
        return instance_type_info_from_ec2(records[0], region=target_region)

    def validate_instance_type(self, instance_type: str) -> dict[str, Any]:
        """Classify an instance type as valid / invalid, with friendly normalization.

        The offering APIs collapse "unknown instance type" and "valid type with
        zero offerings" into the same empty result. This method separates them so
        callers can tell a typo from genuine unavailability:

        * EC2 ``DescribeInstanceTypes`` is consulted for every type; an
          ``InvalidInstanceType`` marks it invalid, an empty result means the
          type is not offered in the region consulted, and a transient API error
          leaves it valid-but-unverified with a note.
        * Friendly aliases are expanded (``p6-b200`` -> ``p6-b200.48xlarge``,
          ``p6-b300`` -> ``p6-b300.48xlarge``) and UltraServer-only families
          (the ``gb200``/``gb300`` and ``verarubin`` NVL72 systems, sold only as
          ``P6e-GB`` and ``P7-VeraRubin`` UltraServers) are flagged
          invalid-for-``InstanceType`` with guidance toward the UltraServer
          search flow. A trn3's Trainium3 devices, which EC2 lists under
          ``GpuInfo``, are not counted as GPUs.

        Returns a dict: ``requested``, ``instance_type`` (canonical), ``valid``,
        ``known``, ``note``, ``gpu_count``.

        ``known`` means "EC2 returned a description for this type in the region
        consulted". It used to mean "present in our hardcoded GPU catalog"; that
        catalog is gone, so the flag now reflects live confirmation. It is
        reported for information (as ``known_instance_type``) and never gates
        anything.

        Note the three-way outcome, which callers do depend on: a bogus type is
        ``valid=False``; a real type the consulted region does not offer stays
        ``valid=True`` with an explanatory ``note`` and ``known=False``; and a
        confirmed type is ``valid=True, known=True``. Collapsing the middle case
        into ``valid=False`` would reject a p5 in a region that merely lacks it,
        which is what the removed catalog used to paper over.
        """
        canonical, note = blocks.normalize_instance_type(instance_type)
        result: dict[str, Any] = {
            "requested": instance_type,
            "instance_type": canonical,
            "valid": True,
            "known": False,
            "note": note,
            "gpu_count": None,
        }

        # UltraServer-only families are real accelerators but not standalone EC2
        # instance types, so InstanceType-based searches can never resolve them.
        if (instance_type or "").strip().lower() in blocks.NON_STANDALONE_INSTANCE_NOTES:
            result["valid"] = False
            return result

        # Ask EC2, separating "invalid type" from "not offered here" from
        # "API error". An empty result is the middle case: the type is real but
        # this region does not offer it, so it must not be reported invalid.
        region = self.config.default_region
        try:
            ec2 = self._client("ec2", region_name=region)
            response = ec2.describe_instance_types(InstanceTypes=[canonical])
            types = response.get("InstanceTypes", [])
            if not types:
                result["note"] = note or (
                    f"Instance type is not offered in {region}; it may exist in another region."
                )
                return result
            result["known"] = True
            # Sum across models rather than reading Gpus[0] so a heterogeneous
            # accelerator list is not undercounted. trn3 lists its Trainium3
            # devices as GpuInfo entries; they are Neuron devices, not GPUs.
            result["gpu_count"] = sum(int(gpu.get("Count") or 0) for gpu in gpu_entries(types[0]))
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code in ("InvalidInstanceType", "InvalidParameterValue"):
                result["valid"] = False
            else:
                logger.debug("Could not verify instance type %s: %s", canonical, e)
                result["note"] = note or f"Could not verify instance type via EC2 ({code or e})."
        except Exception as e:
            logger.debug("Unexpected error validating instance type %s: %s", canonical, e)
            result["note"] = note or f"Could not verify instance type: {e}"
        return result

    def check_instance_available_in_region(self, instance_type: str, region: str) -> bool:
        """Check whether an instance type is offered in a region.

        Returns ``True``/``False`` only from a *successful* offerings lookup, so a
        ``False`` genuinely means "not offered in this region". If the underlying
        DescribeInstanceTypeOfferings call fails (throttling, expired/invalid
        credentials, denied permissions, region not opted in) this raises
        :class:`CapacityCheckError` instead of silently returning ``False`` — a
        failed check must not be reported to the user as "not available".
        """
        cache_key = f"{region}"
        if cache_key not in self._offerings_cache:
            try:
                ec2 = self._client("ec2", region_name=region)
                paginator = ec2.get_paginator("describe_instance_type_offerings")
                offerings = set()
                for page in paginator.paginate(LocationType="region"):
                    for offering in page["InstanceTypeOfferings"]:
                        offerings.add(offering["InstanceType"])
                self._offerings_cache[cache_key] = offerings
            except (ClientError, BotoCoreError) as e:
                logger.warning("Failed to check instance offerings in %s: %s", region, e)
                raise CapacityCheckError(
                    f"Could not check instance availability in {region}: {e}"
                ) from e

        return instance_type in self._offerings_cache[cache_key]

    def get_availability_zones(self, region: str) -> list[str]:
        """Get availability zones for a region."""
        try:
            ec2 = self._client("ec2", region_name=region)
            response = ec2.describe_availability_zones(
                Filters=[{"Name": "state", "Values": ["available"]}]
            )
            return [az["ZoneName"] for az in response["AvailabilityZones"]]
        except ClientError as e:
            logger.warning("Failed to get availability zones for %s: %s", region, e)
            return []
        except Exception as e:
            logger.warning("Unexpected error getting AZs for %s: %s", region, e)
            return []

    def get_offered_availability_zones(self, instance_type: str, region: str) -> list[str]:
        """The available zones of ``region`` that offer ``instance_type``, in zone order.

        Raises :class:`CapacityCheckError` when the offerings lookup fails, so a
        failed check is never reported as "offered in every zone" (or in none).
        """
        zones = self.get_availability_zones(region)
        try:
            ec2 = self._client("ec2", region_name=region)
            paginator = ec2.get_paginator("describe_instance_type_offerings")
            offered: set[str] = set()
            for page in paginator.paginate(
                LocationType="availability-zone",
                Filters=[{"Name": "instance-type", "Values": [instance_type]}],
            ):
                for offering in page["InstanceTypeOfferings"]:
                    offered.add(offering["Location"])
        except (ClientError, BotoCoreError) as e:
            raise CapacityCheckError(
                f"Could not check which Availability Zones of {region} offer {instance_type}: {e}"
            ) from e
        return [zone for zone in zones if zone in offered]

    def get_az_coverage(self, instance_type: str, region: str) -> float | None:
        """Get the fraction of AZs in a region that offer this instance type.

        Returns a value between 0.0 and 1.0, or None if we can't determine it.
        Constrained instances are often available in fewer AZs.
        """
        try:
            ec2 = self._client("ec2", region_name=region)
            total_azs = self.get_availability_zones(region)
            if not total_azs:
                return None

            paginator = ec2.get_paginator("describe_instance_type_offerings")
            offering_azs = set()
            for page in paginator.paginate(
                LocationType="availability-zone",
                Filters=[{"Name": "instance-type", "Values": [instance_type]}],
            ):
                for offering in page["InstanceTypeOfferings"]:
                    offering_azs.add(offering["Location"])

            return len(offering_azs) / len(total_azs) if total_azs else None
        except Exception as e:
            logger.warning("Failed to get AZ coverage for %s in %s: %s", instance_type, region, e)
            return None

    @staticmethod
    def instance_pool_for(instance_type: str) -> tuple[str, tuple[str, ...]] | None:
        """Return (pool name, member types) for the first catalog pool containing the type.

        AWS documents that ``GetSpotPlacementScores`` needs at least three
        instance types to return meaningful scores, so every SPS request this
        checker makes is scoped to a reviewed instance pool from
        ``scripts/accelerator_catalog.py`` (the same catalog the capacity
        poller uses). Returns ``None`` when no pool contains the type — and,
        as a deliberate degradation, when the pool catalog is unavailable (an
        installed wheel running outside a repository checkout ships without
        ``scripts/``): an honest "no score obtained" beats a known-invalid
        single-type request in both cases.
        """
        lookup = _pool_catalog_lookup()
        if lookup is None:
            logger.debug(
                "instance pool catalog (scripts/accelerator_catalog.py) is unavailable; "
                "treating %s as unpooled and skipping Spot Placement Scores",
                sanitize_log_value(instance_type),
            )
            return None
        pool = lookup(instance_type)
        if pool is None:
            return None
        return (pool.name, pool.members)

    def get_spot_placement_score(
        self, instance_type: str, region: str, target_capacity: int = 1
    ) -> dict[str, int]:
        """
        Get the Spot Placement Score for the instance pool containing a type.

        The Spot Placement Score (1-10) indicates the likelihood of getting
        spot capacity. Higher scores mean better availability. The request
        carries the full member list of the first catalog pool containing
        ``instance_type`` — never the single type, which AWS documents as
        returning misleadingly low scores — so the score describes the pool
        at ``target_capacity``, not one instance type.

        Returns:
            Dict mapping AZ to score (1-10). Empty when no pool contains the
            type (no request is made) or the API reports the type/region as
            unsupported.

        Raises:
            SpotPlacementConfigLimitError: the account has queried too many
                distinct SPS configurations in the rolling window
                (``MaxConfigLimitExceeded``). Surfaced as a distinct condition
                because "refused" must never be mistaken for "no capacity
                data exists".
        """
        pool = self.instance_pool_for(instance_type)
        if pool is None:
            logger.info(
                "no instance pool contains %s; skipping the Spot Placement Score request "
                "(a single-type request returns misleadingly low scores)",
                sanitize_log_value(instance_type),
            )
            return {}
        pool_name, members = pool
        try:
            ec2 = self._client("ec2", region_name=region)

            response = ec2.get_spot_placement_scores(
                InstanceTypes=list(members),
                TargetCapacity=target_capacity,
                TargetCapacityUnitType="units",
                RegionNames=[region],
                SingleAvailabilityZone=False,
            )

            scores = {}
            for recommendation in response.get("SpotPlacementScores", []):
                # Regional score
                if "AvailabilityZoneId" not in recommendation:
                    scores["regional"] = recommendation.get("Score", 0)
                else:
                    az_id = recommendation["AvailabilityZoneId"]
                    scores[az_id] = recommendation.get("Score", 0)

            return scores

        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            if error_code == "MaxConfigLimitExceeded":
                logger.warning(
                    "Spot Placement Score request refused (MaxConfigLimitExceeded) for "
                    "pool %s (%s) in %s: the account has queried too many distinct SPS "
                    "configurations in the rolling 24h window",
                    pool_name,
                    sanitize_log_value(instance_type),
                    region,
                )
                raise SpotPlacementConfigLimitError(
                    f"Spot Placement Score request for pool {pool_name} in {region} was "
                    "refused: the account reached its Spot placement configuration limit "
                    "(MaxConfigLimitExceeded)"
                ) from e
            if error_code in ("InvalidParameterValue", "UnsupportedOperation"):
                return {}
            raise
        except Exception as e:
            logger.warning(
                "Failed to get spot placement scores for %s in %s: %s",
                sanitize_log_value(instance_type),
                region,
                e,
            )
            return {}

    def get_spot_price_history(
        self, instance_type: str, region: str, days: int = 7
    ) -> list[SpotPriceInfo]:
        """Get spot price history for an instance type, one summary per zone.

        Reads every page of ``DescribeSpotPriceHistory`` for the window. The
        average and the stability (1 minus the coefficient of variation) are
        weighted by how long each price was in effect, not by how many price
        changes were recorded; ``current_price`` is the newest change.
        """
        return self.get_spot_price_history_and_series(instance_type, region, days)[0]

    def get_spot_price_history_and_series(
        self, instance_type: str, region: str, days: int = 7
    ) -> tuple[list[SpotPriceInfo], dict[str, list[float]]]:
        """:meth:`get_spot_price_history` plus each zone's prices, newest first.

        The per-zone series is what trend analysis (``compute_price_trend``)
        reads, so a caller that wants both makes one sweep of the window.
        """
        ec2 = self._client("ec2", region_name=region)

        end_time = datetime.now(UTC)
        start_time = end_time - timedelta(days=days)

        try:
            paginator = ec2.get_paginator("describe_spot_price_history")
            # Group by availability zone; EC2 also returns the change in
            # effect at StartTime, which may be older than the window.
            az_records: dict[str, list[tuple[datetime, float]]] = {}
            for page in paginator.paginate(
                InstanceTypes=[instance_type],
                ProductDescriptions=["Linux/UNIX"],
                StartTime=start_time,
                EndTime=end_time,
            ):
                for item in page["SpotPriceHistory"]:
                    az_records.setdefault(item["AvailabilityZone"], []).append(
                        (item["Timestamp"], float(item["SpotPrice"]))
                    )

            results = []
            series: dict[str, list[float]] = {}
            for az, records in az_records.items():
                records.sort(key=lambda record: record[0])
                prices = [price for _changed_at, price in records]
                series[az] = prices[::-1]
                current = prices[-1]
                avg, std_dev = _time_weighted_mean_and_std(records, start_time, end_time)
                min_price = min(prices)
                max_price = max(prices)

                stability = max(0.0, 1 - std_dev / avg) if avg > 0 else 0

                results.append(
                    SpotPriceInfo(
                        instance_type=instance_type,
                        availability_zone=az,
                        current_price=current,
                        avg_price_7d=avg,
                        min_price_7d=min_price,
                        max_price_7d=max_price,
                        price_stability=stability,
                        window_days=days,
                    )
                )

            return results, series

        except ClientError as e:
            if "InvalidParameterValue" in str(e):
                return [], {}
            raise

    def get_on_demand_price(self, instance_type: str, region: str) -> float | None:
        """Get on-demand price for an instance type."""
        cache_key = f"{instance_type}:{region}"
        if cache_key in self._pricing_cache:
            cached_value = self._pricing_cache[cache_key]
            return float(cached_value) if cached_value is not None else None

        try:
            pricing = self._client("pricing", region_name="us-east-1")

            # Filter on the regionCode product attribute — the AWS region
            # identifier itself — never on the human-readable location name.
            # The former ten-entry region-name map silently returned None
            # for every region outside it, and Price List location strings
            # are not derivable from any published source (eu-north-1 is
            # "EU (Stockholm)", not "Europe (Stockholm)"), so a name map is
            # inherently fragile. regionCode removes the class of bug:
            # verified to return identical prices for all ten formerly
            # mapped regions and correct prices for previously failing ones.
            response = pricing.get_products(
                ServiceCode="AmazonEC2",
                Filters=[
                    {"Type": "TERM_MATCH", "Field": "instanceType", "Value": instance_type},
                    {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
                    {"Type": "TERM_MATCH", "Field": "operatingSystem", "Value": "Linux"},
                    {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
                    {"Type": "TERM_MATCH", "Field": "preInstalledSw", "Value": "NA"},
                    {"Type": "TERM_MATCH", "Field": "capacitystatus", "Value": "Used"},
                ],
                MaxResults=1,
            )

            if response["PriceList"]:
                price_data = json.loads(response["PriceList"][0])
                terms = price_data.get("terms", {}).get("OnDemand", {})
                for term in terms.values():
                    for price_dim in term.get("priceDimensions", {}).values():
                        price = float(price_dim["pricePerUnit"]["USD"])
                        self._pricing_cache[cache_key] = price
                        return price

        except ClientError as e:
            logger.warning(
                "Failed to get on-demand price for %s in %s: %s",
                sanitize_log_value(instance_type),
                region,
                e,
            )
        except Exception as e:
            logger.warning(
                "Unexpected error getting pricing for %s in %s: %s",
                sanitize_log_value(instance_type),
                region,
                e,
            )

        return None

    def estimate_capacity(
        self, instance_type: str, region: str, capacity_type: str = "both"
    ) -> list[CapacityEstimate]:
        """
        Estimate capacity availability using real AWS signals.

        Args:
            instance_type: EC2 instance type
            region: AWS region
            capacity_type: "spot", "on-demand", or "both"

        Returns:
            List of CapacityEstimate objects
        """
        estimates = []

        # Check if instance type is available in region
        if not self.check_instance_available_in_region(instance_type, region):
            return [
                CapacityEstimate(
                    instance_type=instance_type,
                    region=region,
                    availability_zone=None,
                    capacity_type="both",
                    availability="unavailable",
                    confidence=1.0,
                    recommendation=f"{instance_type} is not available in {region}",
                    details={"reason": "Instance type not offered in region"},
                )
            ]

        # Describe the type where it is being checked: the default Region may
        # not offer it, and the GPU facts would be lost.
        instance_info = self._region_instance_info(instance_type, region)

        if capacity_type in ("spot", "both"):
            spot_estimates = self._estimate_spot_capacity(instance_type, region, instance_info)
            estimates.extend(spot_estimates)

        if capacity_type in ("on-demand", "both"):
            # Pass spot placement scores to on-demand estimator as a scarcity signal
            spot_scores = {}
            if capacity_type == "on-demand":
                try:
                    spot_scores = self.get_spot_placement_score(instance_type, region)
                except SpotPlacementConfigLimitError:
                    # The refusal is already logged distinctly; the on-demand
                    # estimate degrades to its other scarcity signals.
                    spot_scores = {}
            # If we already fetched spot estimates, extract the scores from them
            if spot_estimates := [e for e in estimates if e.capacity_type == "spot"]:
                spot_scores = {
                    e.availability_zone or "unknown": e.details.get("spot_placement_score", 0)
                    for e in spot_estimates
                    if e.details.get("spot_placement_score") is not None
                }
            # Also gather spot price data for price-ratio signal
            spot_prices = self.get_spot_price_history(instance_type, region)
            od_estimate = self._estimate_on_demand_capacity(
                instance_type, region, instance_info, spot_scores, spot_prices
            )
            if od_estimate:
                estimates.append(od_estimate)

        return estimates

    def estimate_on_demand_capacity(
        self, instance_type: str, region: str, *, spot_placement_scores: dict[str, int]
    ) -> CapacityEstimate | None:
        """The On-Demand estimate of :meth:`estimate_capacity`, for a caller that holds the scores.

        ``spot_placement_scores`` are the scores of the type's instance pool
        in the Region, as :meth:`get_spot_placement_score` returns them (empty
        when none were obtained). The estimate makes no Spot placement score
        request of its own: the AWS PCS Region ranking asks for each pool once
        per Region and shares the answer between its Spot and On-Demand node
        groups. Everything else is read as ``estimate_capacity(...,
        "on-demand")`` reads it: the account's launch outcomes first, then
        the market signals.
        """
        return self._estimate_on_demand_capacity(
            instance_type,
            region,
            self._region_instance_info(instance_type, region),
            spot_placement_scores,
        )

    def _estimate_spot_capacity(
        self, instance_type: str, region: str, instance_info: InstanceTypeInfo | None
    ) -> list[CapacityEstimate]:
        """Estimate spot capacity using pooled Spot Placement Scores and price history."""
        estimates = []

        # Spot Placement Score (primary signal), requested for the instance
        # pool containing the type. Three distinct non-score outcomes exist
        # and must stay distinguishable: the type is in no pool (no request
        # made), the account's configuration limit refused the request, or
        # the API had nothing to say. None of them may borrow the confidence
        # reserved for a real score.
        pool = self.instance_pool_for(instance_type)
        sps_target_capacity = 1
        placement_scores: dict[str, int] = {}
        if pool is None:
            sps_note = (
                f"no placement score was obtained: {instance_type} belongs to no "
                "instance pool, and a single-type request returns misleadingly "
                "low scores"
            )
        else:
            sps_note = "no placement score was obtained"
            try:
                placement_scores = self.get_spot_placement_score(
                    instance_type, region, sps_target_capacity
                )
            except SpotPlacementConfigLimitError:
                sps_note = (
                    "no placement score was obtained: the account reached its Spot "
                    "placement configuration limit (MaxConfigLimitExceeded)"
                )

        # Get spot prices for pricing info
        spot_prices = self.get_spot_price_history(instance_type, region)
        price_by_az = {sp.availability_zone: sp for sp in spot_prices}

        on_demand_price = self.get_on_demand_price(instance_type, region)

        if placement_scores:
            # Use Spot Placement Score as primary signal
            pool_name = pool[0] if pool is not None else "unknown"
            regional_score = placement_scores.get("regional", 0)

            # One row per zone that sells the type: the regional score says
            # nothing about a zone where the type cannot launch at all.
            for az in self.get_offered_availability_zones(instance_type, region):
                # Try to get AZ-specific score, fall back to regional
                az_id = az  # Note: might need to map zone name to zone ID
                score = placement_scores.get(az_id, regional_score)

                # Convert score (1-10) to availability
                if score >= 8:
                    availability = "high"
                    recommendation = "Excellent spot availability"
                elif score >= 5:
                    availability = "medium"
                    recommendation = "Good spot availability, some interruption risk"
                elif score >= 3:
                    availability = "low"
                    recommendation = "Limited spot capacity, consider alternatives"
                else:
                    availability = "low"
                    recommendation = "Very limited spot capacity"

                spot_info = price_by_az.get(az)
                price = spot_info.current_price if spot_info else None

                details: dict[str, Any] = {
                    "spot_placement_score": score,
                    # The score describes the pool's fleet at the stated
                    # target capacity, not this one instance type.
                    "score_interpretation": (
                        f"{score}/10 for instance pool {pool_name} "
                        f"at target capacity {sps_target_capacity}"
                    ),
                    "spot_pool": pool_name,
                    "sps_target_capacity": sps_target_capacity,
                }

                if spot_info:
                    details["current_price"] = spot_info.current_price
                    details["avg_price_7d"] = spot_info.avg_price_7d
                    details["price_stability"] = f"{spot_info.price_stability:.2f}"

                if on_demand_price and price:
                    savings = (1 - price / on_demand_price) * 100
                    details["savings_vs_on_demand"] = f"{savings:.1f}%"
                    details["on_demand_price"] = on_demand_price

                estimates.append(
                    CapacityEstimate(
                        instance_type=instance_type,
                        region=region,
                        availability_zone=az,
                        capacity_type="spot",
                        availability=availability,
                        confidence=0.85,  # Spot Placement Score is reliable
                        price_per_hour=price,
                        recommendation=recommendation,
                        details=details,
                    )
                )

        elif spot_prices:
            # Fall back to price-based estimation if no placement score
            for spot_info in spot_prices:
                # Use price stability as a proxy (less reliable)
                if spot_info.price_stability > 0.8:
                    availability = "medium"
                    recommendation = "Spot prices stable, likely available"
                elif spot_info.price_stability > 0.5:
                    availability = "low"
                    recommendation = "Spot prices volatile, capacity uncertain"
                else:
                    availability = "low"
                    recommendation = "High price volatility, limited capacity likely"

                details = {
                    "current_price": spot_info.current_price,
                    "avg_price_7d": spot_info.avg_price_7d,
                    "price_stability": f"{spot_info.price_stability:.2f}",
                    "note": f"Estimate based on price history; {sps_note}",
                }

                if on_demand_price:
                    savings = (1 - spot_info.current_price / on_demand_price) * 100
                    details["savings_vs_on_demand"] = f"{savings:.1f}%"

                estimates.append(
                    CapacityEstimate(
                        instance_type=instance_type,
                        region=region,
                        availability_zone=spot_info.availability_zone,
                        capacity_type="spot",
                        availability=availability,
                        confidence=0.5,  # Lower confidence without placement score
                        price_per_hour=spot_info.current_price,
                        recommendation=f"{recommendation} ({sps_note})",
                        details=details,
                    )
                )

        if not estimates:
            estimates.append(
                CapacityEstimate(
                    instance_type=instance_type,
                    region=region,
                    availability_zone=None,
                    capacity_type="spot",
                    availability="unknown",
                    confidence=0.1,
                    recommendation=(
                        f"No spot data available for {instance_type} in {region}; {sps_note}"
                    ),
                    details={"reason": f"No spot price history, and {sps_note}"},
                )
            )

        return estimates

    def _estimate_on_demand_capacity(
        self,
        instance_type: str,
        region: str,
        instance_info: InstanceTypeInfo | None,
        spot_placement_scores: dict[str, int] | None = None,
        spot_prices: list[SpotPriceInfo] | None = None,
    ) -> CapacityEstimate | None:
        """Estimate on-demand capacity using live signals for ALL instance types.

        Uses spot placement scores, instance size (vCPUs, memory, GPUs),
        pricing, and spot-to-on-demand price ratios as universal scarcity
        signals — no hardcoded instance families or GPU type lists.
        """
        on_demand_price = self.get_on_demand_price(instance_type, region)

        is_offered = self.check_instance_available_in_region(instance_type, region)

        if not is_offered:
            return CapacityEstimate(
                instance_type=instance_type,
                region=region,
                availability_zone=None,
                capacity_type="on-demand",
                availability="unavailable",
                confidence=1.0,
                recommendation=f"{instance_type} is not offered in {region}",
                details={"reason": "Instance type not offered in region"},
            )

        # Fetch spot placement scores if not provided (on-demand only mode)
        if spot_placement_scores is None:
            try:
                spot_placement_scores = self.get_spot_placement_score(instance_type, region)
            except SpotPlacementConfigLimitError:
                # Logged distinctly at the source; degrade to the other
                # universal scarcity signals rather than failing the estimate.
                spot_placement_scores = {}

        if spot_prices is None:
            spot_prices = self.get_spot_price_history(instance_type, region)

        az_coverage = self.get_az_coverage(instance_type, region)

        # The account's own recent launches come first; without a verdict
        # from them, the market signals decide.
        launch_outcomes = self.get_recent_launch_outcomes(instance_type, region)
        source = "launch_outcomes"
        assessment = self._launch_outcome_assessment(instance_type, launch_outcomes)
        if assessment is None:
            source = "market_signals"
            assessment = self._assess_on_demand_availability(
                instance_type,
                instance_info,
                on_demand_price,
                spot_placement_scores,
                spot_prices,
                az_coverage,
            )
        availability, confidence, recommendation = assessment

        if on_demand_price:
            recommendation += f" Price: ${on_demand_price:.4f}/hr."
        else:
            confidence -= 0.1
            recommendation += " Pricing data unavailable."

        details: dict[str, Any] = {
            "price_per_hour": on_demand_price,
            "is_gpu": instance_info.is_gpu if instance_info else False,
            "availability_source": source,
        }
        if launch_outcomes is not None:
            details["launch_outcomes"] = {"hours": LAUNCH_OUTCOME_HOURS, **launch_outcomes}
        if spot_placement_scores:
            scores = [s for s in spot_placement_scores.values() if s > 0]
            if scores:
                details["avg_spot_placement_score"] = round(sum(scores) / len(scores), 1)

        return CapacityEstimate(
            instance_type=instance_type,
            region=region,
            availability_zone=None,
            capacity_type="on-demand",
            availability=availability,
            confidence=confidence,
            price_per_hour=on_demand_price,
            recommendation=recommendation,
            details=details,
        )

    def get_recent_launch_outcomes(self, instance_type: str, region: str) -> dict[str, int] | None:
        """The account's launch outcomes for the type in the Region over ``LAUNCH_OUTCOME_HOURS``.

        The capacity poller records them on its snapshots from CloudTrail
        (``historical.launch_outcomes``); this sums the window's snapshots
        that carry them, read with one query through this checker's session
        (two hours of snapshots are a few kilobytes, one page). ``None`` when
        none does, or when the history cannot be read (the table is not
        deployed, access is denied), so the estimate keeps to its market
        signals.
        """
        from boto3.dynamodb.conditions import Key

        from .history import LAUNCH_OUTCOME_FIELDS, history_table_location, make_pk

        cutoff = (datetime.now(UTC) - timedelta(hours=LAUNCH_OUTCOME_HOURS)).isoformat()
        try:
            table_name, table_region = history_table_location()
            with self._client_lock:
                dynamodb = self._session.resource("dynamodb", region_name=table_region)
            response = dynamodb.Table(table_name).query(
                KeyConditionExpression=Key("pk").eq(make_pk(instance_type, region))
                & Key("sk").gte(cutoff)
            )
        except Exception as e:
            logger.debug(
                "No launch outcomes for %s in %s: %s", sanitize_log_value(instance_type), region, e
            )
            return None
        items = response.get("Items") if isinstance(response, dict) else None
        recorded = [
            item
            for item in items or []
            if isinstance(item, dict) and all(field in item for field in LAUNCH_OUTCOME_FIELDS)
        ]
        if not recorded:
            return None
        return {
            field: sum(int(item[field]) for item in recorded) for field in LAUNCH_OUTCOME_FIELDS
        }

    @staticmethod
    def _launch_outcome_assessment(
        instance_type: str, launch_outcomes: dict[str, int] | None
    ) -> tuple[str, float, str] | None:
        """On-Demand availability from the account's own recent launches, when they decide it.

        On-Demand capacity failures with no On-Demand launch mean low
        availability, and launches with no failure high. No data, no
        On-Demand attempt, or both outcomes decide nothing (``None``).
        """
        if not launch_outcomes:
            return None
        failures = launch_outcomes.get("launch_failures_on_demand", 0)
        launches = launch_outcomes.get("launches_on_demand", 0)
        if failures and not launches:
            return (
                "low",
                LAUNCH_OUTCOME_CONFIDENCE,
                f"On-demand launches of {instance_type} in this account failed in the last "
                f"{LAUNCH_OUTCOME_HOURS} hours: EC2 refused {failures} instance pool(s) for "
                "lack of capacity and launched none."
                " Capacity reservations or Capacity Blocks are strongly recommended.",
            )
        if launches and not failures:
            return (
                "high",
                LAUNCH_OUTCOME_CONFIDENCE,
                f"On-demand {instance_type} launched {launches} instance(s) in this account in "
                f"the last {LAUNCH_OUTCOME_HOURS} hours with no capacity failure.",
            )
        return None

    @staticmethod
    def _assess_on_demand_availability(
        instance_type: str,
        instance_info: InstanceTypeInfo | None,
        on_demand_price: float | None,
        spot_placement_scores: dict[str, int] | None = None,
        spot_prices: list[SpotPriceInfo] | None = None,
        az_coverage: float | None = None,
    ) -> tuple[str, float, str]:
        """Assess on-demand availability using only live market signals.

        Five live signals, zero hardcoded instance families:
        1. Spot placement score — AWS's own capacity assessment (1-10)
        2. Spot-to-on-demand price ratio — when spot approaches on-demand price,
           the spot market has very little excess capacity
        3. Spot price volatility — unstable prices reflect capacity fluctuations
        4. AZ coverage — fraction of AZs that offer this instance type;
           constrained instances are often available in fewer AZs
        5. Spot price availability — how many AZs have spot price data;
           missing price data in some AZs suggests limited capacity there

        Confidence scales with the number of live signals available.
        When no signals exist, returns "unknown" rather than guessing.

        Returns:
            Tuple of (availability, confidence, recommendation)
        """
        price = on_demand_price or 0
        gpu_count = instance_info.gpu_count if instance_info else 0
        gpu_type = (instance_info.gpu_type or "") if instance_info else ""
        total_gpu_mem = instance_info.gpu_memory_gib if instance_info else 0

        # --- Signal 1: Spot placement score ---
        avg_spot_score = 0.0
        has_spot_score = False
        if spot_placement_scores:
            scores = [s for s in spot_placement_scores.values() if s > 0]
            if scores:
                avg_spot_score = sum(scores) / len(scores)
                has_spot_score = True

        # --- Signal 2 & 3: Spot price ratio and volatility ---
        avg_spot_ratio = 0.0
        avg_stability = 1.0
        has_price_signal = False
        if spot_prices and price > 0:
            ratios = [sp.current_price / price for sp in spot_prices if sp.current_price > 0]
            if ratios:
                avg_spot_ratio = sum(ratios) / len(ratios)
                has_price_signal = True
            stabilities = [sp.price_stability for sp in spot_prices]
            avg_stability = sum(stabilities) / len(stabilities)

        # --- Signal 4: AZ coverage (passed in from caller) ---
        has_az_signal = az_coverage is not None

        # --- Combine live signals into scarcity (0.0 - 1.0) ---
        scarcity = 0.0
        signal_count = 0

        if has_spot_score:
            signal_count += 1
            if avg_spot_score <= 2:
                scarcity += 0.5
            elif avg_spot_score <= 4:
                scarcity += 0.3
            elif avg_spot_score <= 6:
                scarcity += 0.15

        if has_price_signal:
            signal_count += 1
            # Spot price near on-demand = spot market has minimal excess capacity
            if avg_spot_ratio >= 0.9:
                scarcity += 0.3
            elif avg_spot_ratio >= 0.7:
                scarcity += 0.15
            elif avg_spot_ratio >= 0.5:
                scarcity += 0.05

            # Price instability = capacity fluctuations
            if avg_stability < 0.6:
                scarcity += 0.1
            elif avg_stability < 0.8:
                scarcity += 0.05

        if has_az_signal and az_coverage is not None:
            signal_count += 1
            # Available in fewer than half the AZs = constrained
            if az_coverage <= 0.3:
                scarcity += 0.2
            elif az_coverage <= 0.5:
                scarcity += 0.1

        # --- Confidence scales with signal count ---
        confidence = min(0.5 + (signal_count * 0.12), 0.9)

        # --- Map scarcity to availability ---
        desc = _instance_desc(instance_type, gpu_count, gpu_type, total_gpu_mem)

        if signal_count == 0:
            # No live data — be honest about it
            return (
                "unknown",
                0.3,
                f"No live capacity signals available for {instance_type}."
                " Unable to assess on-demand availability.",
            )

        if scarcity >= 0.6:
            return (
                "low",
                confidence,
                f"On-demand {desc} is extremely scarce based on live capacity signals."
                " Capacity reservations or Capacity Blocks are strongly recommended.",
            )

        if scarcity >= 0.35:
            return (
                "low",
                confidence,
                f"On-demand {desc} has limited availability based on live capacity signals."
                " Consider capacity reservations.",
            )

        if scarcity >= 0.15:
            return (
                "medium",
                confidence,
                f"On-demand {instance_type} may have constrained availability"
                " based on current market conditions.",
            )

        return (
            "high",
            confidence,
            f"On-demand capacity likely available for {instance_type}"
            " based on live capacity signals.",
        )

    def recommend_capacity_type(
        self, instance_type: str, region: str, fault_tolerance: str = "medium"
    ) -> tuple[str, str]:
        """
        Recommend spot vs on-demand based on actual capacity and requirements.

        Args:
            instance_type: EC2 instance type
            region: AWS region
            fault_tolerance: "high" (can handle interruptions),
                           "medium" (some tolerance),
                           "low" (needs stability)

        Returns:
            Tuple of (recommended_capacity_type, explanation)
        """
        estimates = self.estimate_capacity(instance_type, region, "both")

        spot_estimates = [e for e in estimates if e.capacity_type == "spot"]
        od_estimates = [e for e in estimates if e.capacity_type == "on-demand"]

        # Check for unavailable
        if any(e.availability == "unavailable" for e in estimates):
            return "unavailable", f"{instance_type} is not available in {region}"

        # Get best spot option (highest availability)
        best_spot = None
        if spot_estimates:
            available_spots = [e for e in spot_estimates if e.availability != "unknown"]
            if available_spots:
                # Sort by availability (high > medium > low) then by price
                avail_order = {"high": 0, "medium": 1, "low": 2}
                best_spot = min(
                    available_spots,
                    key=lambda x: (avail_order.get(x.availability, 3), x.price_per_hour or 999),
                )

        od_estimate = od_estimates[0] if od_estimates else None

        # Decision logic based on fault tolerance and actual availability
        if fault_tolerance == "low":
            if od_estimate and od_estimate.availability in ("high", "medium"):
                return "on-demand", "Low fault tolerance requires stable on-demand capacity"
            return (
                "on-demand",
                "On-demand recommended but capacity may be limited; consider capacity reservation",
            )

        if best_spot:
            if best_spot.availability == "high":
                savings = ""
                if best_spot.price_per_hour and od_estimate and od_estimate.price_per_hour:
                    pct = (1 - best_spot.price_per_hour / od_estimate.price_per_hour) * 100
                    savings = f" (save ~{pct:.0f}%)"
                return "spot", f"High spot availability (score-based){savings}"

            if best_spot.availability == "medium":
                if fault_tolerance == "high":
                    return "spot", "Medium spot availability acceptable with high fault tolerance"
                return (
                    "on-demand",
                    "Spot availability is medium; on-demand recommended for reliability",
                )

            # ``unknown`` values were filtered above; high and medium already
            # returned, so low is the only remaining availability in the model.
            if fault_tolerance == "high":
                return (
                    "spot",
                    "Low spot availability but acceptable with high fault tolerance",
                )
            return "on-demand", "Spot capacity is limited; on-demand recommended"

        # Default to on-demand
        return "on-demand", "On-demand recommended (spot availability unknown or limited)"

    # -------------------------------------------------------------------------
    # Capacity Reservations (ODCRs) and Capacity Blocks for ML
    # -------------------------------------------------------------------------

    def list_capacity_reservations(
        self,
        region: str,
        instance_type: str | None = None,
        state: str | None = "active",
        *,
        include_pricing: bool = False,
    ) -> list[dict[str, Any]]:
        """
        List EC2 On-Demand Capacity Reservations (ODCRs) in a region.

        Args:
            region: AWS region to query
            instance_type: Filter by instance type (optional)
            state: Filter by state — "active" (default), or None for all
            include_pricing: Enrich each reservation with On-Demand pricing
                (per-instance-hour, whole-reservation per-hour, per-GPU-hour).
                Adds one Pricing API call per distinct instance type (cached), so
                it is opt-in and off by default to keep the plain list fast.

        Returns:
            List of reservation dictionaries with availability details

        Raises:
            ClientError / BotoCoreError: EC2 refused the call (a denied
                permission, throttling, a Region not enabled). It is not
                reported as "no reservations"; multi-Region callers record it
                per Region.
        """
        ec2 = self._client("ec2", region_name=region)

        filters: list[dict[str, Any]] = []
        if state:
            filters.append({"Name": "state", "Values": [state]})
        if instance_type:
            filters.append({"Name": "instance-type", "Values": [instance_type]})

        reservations: list[dict[str, Any]] = []
        paginator = ec2.get_paginator("describe_capacity_reservations")
        page_kwargs: dict[str, Any] = {}
        if filters:
            page_kwargs["Filters"] = filters

        for page in paginator.paginate(**page_kwargs):
            for cr in page.get("CapacityReservations", []):
                total = cr.get("TotalInstanceCount", 0)
                available = cr.get("AvailableInstanceCount", 0)
                used = total - available

                entry = {
                    "type": "odcr",
                    "reservation_id": cr.get("CapacityReservationId"),
                    "instance_type": cr.get("InstanceType"),
                    "availability_zone": cr.get("AvailabilityZone"),
                    "region": region,
                    "state": cr.get("State"),
                    "total_instances": total,
                    "available_instances": available,
                    "used_instances": used,
                    "utilization_pct": round(used / total * 100, 1) if total else 0,
                    "instance_platform": cr.get("InstancePlatform"),
                    "tenancy": cr.get("Tenancy"),
                    "instance_match_criteria": cr.get("InstanceMatchCriteria"),
                    "start_date": (cr["StartDate"].isoformat() if cr.get("StartDate") else None),
                    "end_date": (cr["EndDate"].isoformat() if cr.get("EndDate") else None),
                    "end_date_type": cr.get("EndDateType"),
                    "tags": {t["Key"]: t["Value"] for t in cr.get("Tags", [])},
                }
                if include_pricing:
                    self._enrich_reservation_pricing(entry, region)
                reservations.append(entry)

        return reservations

    def gpus_per_instance(self, instance_type: str, region: str) -> int | None:
        """GPUs per instance of a type in a Region, memoized per type+region.

        Used for per-GPU-hour pricing and to turn a GPU count into instances.
        Returns ``None`` when the type cannot be described, which callers treat
        as "omit the per-GPU figure" rather than as zero GPUs — reporting a
        per-GPU-hour price of infinity, or silently dividing by a wrong count,
        would be worse than omitting it.
        """
        info = self._region_instance_info(instance_type, region)
        return info.gpu_count if info else None

    def _region_instance_info(self, instance_type: str, region: str) -> InstanceTypeInfo | None:
        """``get_instance_info`` in ``region``, memoized per type+region."""
        key = (instance_type, region)
        if key not in self._instance_info_cache:
            self._instance_info_cache[key] = self.get_instance_info(instance_type, region=region)
        return self._instance_info_cache[key]

    def _enrich_reservation_pricing(self, reservation: dict[str, Any], region: str) -> None:
        """Add On-Demand pricing keys to a reservation dict, in place.

        ODCRs bill at the On-Demand rate for the reserved instance type, so the
        per-instance-hour / per-hour / per-GPU-hour figures mirror the Capacity
        Block pricing surface (see :func:`blocks.compute_reservation_pricing`) and
        let a caller rank and compare reservations the same way it ranks blocks.
        Pricing that can't be resolved is recorded as ``None`` — never fatal.
        """
        instance_type = reservation.get("instance_type")
        if not instance_type:
            return
        try:
            on_demand = self.get_on_demand_price(instance_type, region)
        except Exception as e:  # pricing is supplementary; never fail the listing
            logger.debug("On-demand price lookup failed for %s in %s: %s", instance_type, region, e)
            on_demand = None

        gpus_per_instance = self.gpus_per_instance(str(instance_type), region)

        pricing = blocks.compute_reservation_pricing(
            on_demand, reservation.get("total_instances"), gpus_per_instance
        )
        reservation["on_demand_price_per_hour"] = (
            round(float(on_demand), 4) if on_demand is not None else None
        )
        reservation["gpus_per_instance"] = gpus_per_instance
        reservation.update(pricing)

    def _build_block_offering(
        self,
        offering: dict[str, Any],
        region: str,
        requested_count: int,
        gpus_per_instance: int | None,
        requested_duration_hours: int,
    ) -> dict[str, Any]:
        """Shape a raw DescribeCapacityBlockOfferings entry into an enriched dict.

        Reports the offering's *actual* duration (the API returns blocks whose
        duration is the closest match to the request, not necessarily equal) and
        adds per-hour / per-GPU-hour pricing derived from the upfront fee.
        ``upfront_fee`` is the raw API value (a string); ``upfront_fee_usd`` is the
        parsed float used for ranking and display.
        """
        start_date = offering.get("StartDate")
        end_date = offering.get("EndDate")

        actual_duration = offering.get("CapacityBlockDurationHours")
        if actual_duration is None:
            minutes = offering.get("CapacityBlockDurationMinutes")
            actual_duration = round(minutes / 60) if minutes else requested_duration_hours

        count = offering.get("InstanceCount")
        if count is None:
            count = requested_count

        pricing = blocks.compute_offering_pricing(
            offering.get("UpfrontFee"), actual_duration, count, gpus_per_instance
        )

        return {
            "type": "capacity_block",
            "offering_id": offering.get("CapacityBlockOfferingId"),
            "instance_type": offering.get("InstanceType"),
            "availability_zone": offering.get("AvailabilityZone"),
            "region": region,
            "instance_count": count,
            "duration_hours": actual_duration,
            "duration_days": blocks.hours_to_days(actual_duration),
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "upfront_fee": offering.get("UpfrontFee"),
            "upfront_fee_usd": pricing["upfront_fee_usd"],
            "price_per_hour": pricing["price_per_hour"],
            "price_per_instance_hour": pricing["price_per_instance_hour"],
            "price_per_gpu_hour": pricing["price_per_gpu_hour"],
            "gpus_per_instance": gpus_per_instance,
            "currency": offering.get("CurrencyCode", "USD"),
            "tenancy": offering.get("Tenancy"),
        }

    def list_capacity_block_offerings(
        self,
        region: str,
        instance_type: str,
        instance_count: int = 1,
        duration_hours: int = 24,
        *,
        earliest_start: datetime | None = None,
        latest_start: datetime | None = None,
        gpus_per_instance: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        List available Capacity Block offerings for ML workloads.

        Capacity Blocks provide guaranteed GPU capacity for a fixed duration
        at a known price — ideal for training jobs with predictable runtimes.
        Queries a single duration in a single region; the date window and the
        multi-duration / multi-region sweep are layered on top by
        :meth:`find_capacity_blocks`.

        Args:
            region: AWS region to query
            instance_type: GPU instance type (e.g. p5.48xlarge, p4d.24xlarge)
            instance_count: Number of instances needed
            duration_hours: Desired block duration in hours (must be a supported value)
            earliest_start: Only return blocks starting on/after this datetime
                (EC2 StartDateRange). Lets callers ask "blocks starting near D1".
            latest_start: Only return blocks starting on/before this datetime.
                EC2's ``EndDateRange`` bounds a block's *end*, so this is sent as
                ``latest_start`` plus the block duration.
            gpus_per_instance: GPUs per instance, used for per-GPU-hour pricing.
                Resolved from the instance specs when omitted.

        Returns:
            List of available capacity block offerings (enriched with pricing).
            All matching pages are followed via NextToken. A Region or
            instance type without Capacity Blocks yields an empty list.

        Raises:
            CapacityBlockRequestError: EC2 refused the request's parameters (an
                invalid duration or instance count, a window it cannot serve).
            CapacityBlockLookupError: the call failed otherwise (a denied
                permission, throttling past the retry budget, an internal error,
                a failed connection); nothing was searched in the Region.
        """
        ec2 = self._client("ec2", region_name=region, config=_CB_RETRY_CONFIG)
        offerings: list[dict[str, Any]] = []

        if gpus_per_instance is None:
            gpus_per_instance = self.gpus_per_instance(instance_type, region)

        api_kwargs: dict[str, Any] = {
            "InstanceType": instance_type,
            "InstanceCount": instance_count,
            "CapacityDurationHours": duration_hours,
        }
        if earliest_start is not None:
            api_kwargs["StartDateRange"] = earliest_start
        if latest_start is not None:
            # EndDateRange is the latest *end* date of an offering. A block
            # that starts at ``latest_start`` ends ``duration_hours`` later, so
            # that is the bound. Sending ``latest_start`` itself dropped every
            # block starting in the last ``duration_hours`` of the window, and
            # once the window was shorter than the duration EC2 rejected the
            # request outright ("The duration is not valid").
            api_kwargs["EndDateRange"] = latest_start + timedelta(hours=duration_hours)

        try:
            next_token: str | None = None
            while True:
                if next_token:
                    api_kwargs["NextToken"] = next_token
                response = ec2.describe_capacity_block_offerings(**api_kwargs)
                for offering in response.get("CapacityBlockOfferings", []):
                    offerings.append(
                        self._build_block_offering(
                            offering, region, instance_count, gpus_per_instance, duration_hours
                        )
                    )
                next_token = response.get("NextToken")
                if not next_token:
                    break
        except ClientError as e:
            kind = _classify_capacity_block_error(e)
            if kind == "request":
                details = e.response.get("Error", {})
                raise CapacityBlockRequestError(
                    region,
                    duration_hours,
                    str(details.get("Code", "")),
                    str(details.get("Message") or e),
                ) from e
            if kind == "other":
                details = e.response.get("Error", {})
                raise CapacityBlockLookupError(
                    region,
                    duration_hours,
                    str(details.get("Code") or "ClientError"),
                    str(details.get("Message") or e),
                ) from e
            # "unsupported": the type/Region has no Capacity Blocks — expected.
        except BotoCoreError as e:
            # A connection or endpoint failure: the Region was not searched.
            raise CapacityBlockLookupError(region, duration_hours, type(e).__name__, str(e)) from e

        return offerings

    def get_capacity_block_trend(
        self,
        instance_type: str,
        region: str,
    ) -> float:
        """
        Estimate the near-term Capacity Block availability trend.

        Asks for 24-hour offerings over the widest window EC2 accepts. The
        first request spans the maximum block length (182 days); when EC2
        refuses it and names the latest end date it allows (live, nine days
        out: "End date must not be later than Sun Nov 08 22:09:44 UTC 2026"),
        the request is repeated once with that end date. Until this method
        honoured that answer the 182-day window was refused in every Region
        and the trend was 0.0 everywhere. The offerings are bucketed into
        daily bins by start date, and the least-squares slope of the counts
        per day is normalized so that a doubling across the window maps to
        about 1.0.

        Returns:
            Trend score from -1.0 to 1.0:
              > 0 = capacity growing (offerings increasing day over day)
              = 0 = stable or no data
              < 0 = capacity shrinking (offerings decreasing day over day)
        """
        ec2 = self._client("ec2", region_name=region, config=_CB_RETRY_CONFIG)

        now = datetime.now(UTC)
        window_end = now + timedelta(days=blocks.MAX_DURATION_DAYS)

        def describe(end: datetime) -> list[dict[str, Any]]:
            """Every offering in the window, following NextToken."""
            found: list[dict[str, Any]] = []
            api_kwargs: dict[str, Any] = {
                "InstanceType": instance_type,
                "InstanceCount": 1,
                "CapacityDurationHours": 24,  # Minimum duration for broadest results
                "StartDateRange": now,
                "EndDateRange": end,
            }
            while True:
                response = ec2.describe_capacity_block_offerings(**api_kwargs)
                found.extend(response.get("CapacityBlockOfferings", []))
                next_token = response.get("NextToken")
                if not next_token:
                    return found
                api_kwargs["NextToken"] = next_token

        try:
            try:
                offerings = describe(window_end)
            except ClientError as e:
                latest_end = _latest_accepted_end_date(e)
                if latest_end is None or latest_end <= now:
                    raise
                window_end = latest_end
                offerings = describe(window_end)
        except ClientError as e:
            kind = _classify_capacity_block_error(e)
            if kind == "request":
                # The trend is a best-effort signal probed for many Regions at
                # once; EC2 refusing the window is a debug line, not a warning,
                # but it is no longer silent.
                logger.debug(
                    "Capacity block trend query rejected for %s in %s: %s",
                    sanitize_log_value(instance_type),
                    region,
                    e,
                )
            elif kind == "other":
                logger.warning(
                    "Capacity block trend query failed for %s in %s: %s",
                    sanitize_log_value(instance_type),
                    region,
                    e,
                )
            return 0.0
        except BotoCoreError as e:
            logger.warning(
                "Capacity block trend query failed for %s in %s: %s",
                sanitize_log_value(instance_type),
                region,
                e,
            )
            return 0.0

        if not offerings:
            return 0.0

        # Bucket offerings into daily bins (day 0 = today, the last day = the
        # window's end). A single bin cannot carry a slope.
        num_days = max(2, math.ceil((window_end - now).total_seconds() / 86400.0))
        bins = [0] * num_days
        for o in offerings:
            start = o.get("StartDate")
            if start is None:
                continue
            day_idx = int((start - now).total_seconds() / 86400.0)
            if 0 <= day_idx < num_days:
                bins[day_idx] += 1

        # Need at least 2 non-zero bins to detect a meaningful trend
        non_zero = sum(1 for b in bins if b > 0)
        if non_zero < 2:
            return 0.0

        # Linear regression: slope of offerings-per-day over time
        # Using least-squares: slope = Σ((x-x̄)(y-ȳ)) / Σ((x-x̄)²)
        n = len(bins)
        x_mean = (n - 1) / 2.0
        y_mean = statistics.mean(bins)

        numerator = sum((i - x_mean) * (bins[i] - y_mean) for i in range(n))
        denominator = sum((i - x_mean) ** 2 for i in range(n))
        slope = numerator / denominator

        # Normalize slope to -1..1 range relative to the mean offering count.
        # A slope of +y_mean across the window would be a doubling → maps to ~1.0.
        normalized = slope * num_days / (y_mean * 2)

        return round(max(-1.0, min(1.0, normalized)), 4)

    def list_all_reservations(
        self,
        instance_type: str | None = None,
        regions: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        List all capacity reservations (ODCRs) across deployed regions.

        Args:
            instance_type: Filter by instance type (optional)
            regions: Regions to query (defaults to deployed GCO regions)

        Returns:
            Summary dict with reservations grouped by region. A Region whose
            listing EC2 refused is reported under ``errors`` (``region``,
            ``error_code``, ``error``) while the others still answer.

        Raises:
            CapacityCheckError: every Region refused the listing.
        """
        if not regions:
            from cli.aws_client import get_aws_client

            aws_client = get_aws_client(self.config)
            stacks = aws_client.discover_regional_stacks()
            regions = list(stacks.keys()) if stacks else [self.config.default_region]

        all_reservations: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for region in regions:
            try:
                all_reservations.extend(
                    self.list_capacity_reservations(region, instance_type=instance_type)
                )
            except (ClientError, BotoCoreError) as e:
                errors.append(_region_error(region, e))
        _raise_if_every_region_failed("capacity reservation lookup", regions, errors)

        total_reserved = sum(r["total_instances"] for r in all_reservations)
        total_available = sum(r["available_instances"] for r in all_reservations)

        return {
            "regions_checked": regions,
            "instance_type_filter": instance_type,
            "total_reservations": len(all_reservations),
            "total_reserved_instances": total_reserved,
            "total_available_instances": total_available,
            "reservations": all_reservations,
            "errors": errors,
        }

    def find_capacity_reservations(
        self,
        instance_type: str | None = None,
        regions: list[str] | None = None,
        *,
        min_count: int = 1,
        state: str | None = "active",
        include_pricing: bool = True,
        max_workers: int | None = None,
    ) -> dict[str, Any]:
        """Sweep regions for existing ODCRs in one parallel, ranked call.

        The ODCR counterpart to :meth:`find_capacity_blocks`. It fans out across
        every requested region in parallel, normalizes a friendly instance-type
        alias (``p6-b200`` -> ``p6-b200.48xlarge``), enriches each reservation with
        On-Demand pricing, and returns a single consolidated report ranked
        most-available-first (then cheapest per-GPU-hour). Where
        :meth:`list_all_reservations` simply aggregates region by region, this
        answers "where do I already have free reserved capacity for this instance
        type?" across many regions at once.

        Args:
            instance_type: Instance type or friendly alias to filter by. Omit to
                return every reservation (no type filter).
            regions: Regions to search in parallel (any regions, not just
                deployed); defaults to the deployed GCO regions when omitted.
            min_count: Minimum available instances for the summary to consider the
                search satisfied (does not filter the returned list).
            state: Reservation state filter ("active" by default; None for all).
            include_pricing: Enrich each reservation with On-Demand pricing.
            max_workers: Override the parallel fan-out width.

        Returns:
            A consolidated report dict (see keys assembled below).
        """
        canonical = instance_type
        note: str | None = None
        valid = True
        known = False
        if instance_type:
            validation = self.validate_instance_type(instance_type)
            canonical = validation["instance_type"]
            note = validation["note"]
            valid = validation["valid"]
            known = validation["known"]

        if not regions:
            from cli.aws_client import get_aws_client

            aws_client = get_aws_client(self.config)
            stacks = aws_client.discover_regional_stacks()
            regions = list(stacks.keys()) if stacks else [self.config.default_region]

        report: dict[str, Any] = {
            "instance_type": canonical,
            "requested_instance_type": instance_type,
            "valid_instance_type": valid,
            "known_instance_type": known,
            "note": note,
            "min_count": min_count,
            "state": state,
            "regions_checked": list(regions),
            "reservations_found": 0,
            "reservations": [],
            "ranked": [],
            "best": None,
            "total_reserved_instances": 0,
            "total_available_instances": 0,
            "regions_with_reservations": [],
            "errors": [],
        }

        if instance_type and not valid:
            report["recommendation"] = (
                note or f"'{instance_type}' is not a recognized EC2 instance type."
            )
            return report

        errors: list[dict[str, str]] = []

        def _probe(region: str) -> list[dict[str, Any]]:
            try:
                return self.list_capacity_reservations(
                    region,
                    instance_type=canonical,
                    state=state,
                    include_pricing=include_pricing,
                )
            except Exception as e:
                # Reported per Region below, never as "no reservations there".
                logger.warning("Reservation probe failed for %s in %s: %s", canonical, region, e)
                errors.append(_region_error(region, e))
                return []

        collected: list[dict[str, Any]] = []
        workers = max(1, min(max_workers or _MAX_SEARCH_WORKERS, len(regions)))
        if len(regions) == 1:
            collected.extend(_probe(regions[0]))
        else:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                for result in executor.map(_probe, regions):
                    collected.extend(result)
        errors.sort(key=lambda error: error["region"])
        _raise_if_every_region_failed("capacity reservation lookup", list(regions), errors)

        ranked = blocks.rank_reservations(collected)
        best = ranked[0] if ranked else None
        total_reserved = sum(r.get("total_instances") or 0 for r in collected)
        total_available = sum(r.get("available_instances") or 0 for r in collected)

        report.update(
            {
                "reservations_found": len(collected),
                "reservations": blocks.sort_reservations(collected),
                "ranked": ranked,
                "best": best,
                "total_reserved_instances": total_reserved,
                "total_available_instances": total_available,
                "regions_with_reservations": sorted(
                    {r["region"] for r in collected if r.get("region")}
                ),
                "errors": errors,
                "recommendation": self._summarize_reservation_search(
                    canonical, regions, collected, best, min_count, note
                ),
            }
        )
        return report

    @staticmethod
    def _summarize_reservation_search(
        instance_type: str | None,
        regions: list[str],
        reservations: list[dict[str, Any]],
        best: dict[str, Any] | None,
        min_count: int,
        note: str | None,
    ) -> str:
        """Build a one-line human recommendation for a consolidated ODCR search."""
        label = instance_type or "any instance type"
        if not reservations:
            msg = (
                f"No active On-Demand Capacity Reservations for {label} across "
                f"{len(regions)} region(s). Create one with "
                "'gco capacity create-reservation', or search purchasable Capacity "
                "Blocks with 'gco capacity find-blocks'."
            )
            return f"{note} {msg}" if note else msg

        total_available = sum(r.get("available_instances") or 0 for r in reservations)
        regions_with = sorted({r["region"] for r in reservations if r.get("region")})
        parts = [
            f"Found {len(reservations)} reservation(s) for {label} across "
            f"{len(regions_with)} region(s); {total_available} instance(s) available."
        ]
        # A workload draws on reservations in one Region only, so the request
        # is met when one Region (not the sum of all) has min_count free.
        available_by_region: dict[str, int] = {}
        for r in reservations:
            region = str(r.get("region") or "")
            available_by_region[region] = available_by_region.get(region, 0) + (
                r.get("available_instances") or 0
            )
        if max(available_by_region.values()) < min_count:
            parts.append(
                f"Fewer than the {min_count} requested are free in any one region — "
                "consider creating another reservation or a Capacity Block."
            )
        if best and (best.get("available_instances") or 0) > 0:
            gpu_hr = best.get("price_per_gpu_hour")
            gpu_hr_str = f", ${gpu_hr}/GPU-hr" if gpu_hr is not None else ""
            parts.append(
                f"Most available: {best.get('available_instances')}/"
                f"{best.get('total_instances')} in {best.get('region')}/"
                f"{best.get('availability_zone')} ({best.get('reservation_id')}{gpu_hr_str})."
            )
        msg = " ".join(parts)
        return f"{note} {msg}" if note else msg

    @staticmethod
    def _summarize_block_search(
        instance_type: str,
        regions: list[str],
        offerings: list[dict[str, Any]],
        best: dict[str, Any] | None,
        longest: dict[str, Any] | None,
        note: str | None,
        rejected: list[dict[str, Any]] | None = None,
        skipped: list[dict[str, Any]] | None = None,
    ) -> str:
        """Build a one-line human recommendation for a consolidated block search.

        ``rejected`` lists the (region, duration) probes EC2 refused; they are
        named before any advice, so a refused request is never read as an
        empty one. ``skipped`` lists the longer durations not asked after one.
        """
        rejection = (
            f" EC2 rejected {len(rejected)} probe(s): {_summarize_rejections(rejected)}."
            if rejected
            else ""
        )
        if skipped:
            rejection += f" {len(skipped)} longer duration probe(s) were not asked after a refusal."
        if not offerings:
            msg = (
                f"No Capacity Block offerings for {instance_type} across "
                f"{len(regions)} region(s) in the requested window.{rejection} Try a wider "
                "date range, a shorter duration, more regions, or check back later."
            )
            return f"{note} {msg}" if note else msg

        regions_with = sorted({o["region"] for o in offerings if o.get("region")})
        parts = [
            f"Found {len(offerings)} Capacity Block offering(s) for {instance_type} "
            f"across {len(regions_with)} region(s)."
        ]
        if best:
            price = best.get("price_per_gpu_hour")
            price_str = f", from ${price}/GPU-hr" if price is not None else ""
            parts.append(
                f"Cheapest: {best.get('region')}/{best.get('availability_zone')} "
                f"{best.get('duration_days')}d starting "
                f"{(best.get('start_date') or '')[:16]}{price_str}."
            )
        if longest and longest is not best:
            parts.append(
                f"Longest: {longest.get('duration_days')}d in "
                f"{longest.get('region')}/{longest.get('availability_zone')}."
            )
        msg = " ".join(parts) + rejection
        return f"{note} {msg}" if note else msg

    def find_capacity_blocks(
        self,
        instance_type: str,
        regions: list[str] | None = None,
        *,
        instance_count: int = 1,
        duration_hours: int | None = None,
        duration_days: int | None = None,
        min_duration_hours: int | None = None,
        min_duration_days: int | None = None,
        max_duration_hours: int | None = None,
        max_duration_days: int | None = None,
        earliest_start: str | datetime | None = None,
        latest_start: str | datetime | None = None,
        find_longest: bool = False,
        max_workers: int | None = None,
    ) -> dict[str, Any]:
        """Sweep regions x durations x a date window for Capacity Blocks in one call.

        This is the high-level search that answers "find 1x p6-b200.48xlarge
        across us-east-1/us-east-2/us-west-2/eu-west-1 for durations 1-63 days
        starting 2026-07-01..2026-07-10" without manual multi-call sweeping.

        Because EC2 requires an exact ``CapacityDurationHours`` per query, a
        duration *range* (or ``find_longest``) expands to every documented
        Capacity Block duration in the range. Regions are searched in parallel,
        each asking its durations shortest first, one at a time; once EC2
        refuses a duration's parameters, the Region's longer durations are not
        asked. Offerings are de-duplicated across probes, grouped/sorted by
        region + AZ + start date, and ranked cheapest-first by per-GPU-hour price.

        Args:
            instance_type: GPU instance type or friendly alias (e.g. p6-b200).
            regions: Explicit regions to search (any regions, not just deployed).
                Defaults to the deployed GCO regions when omitted.
            instance_count: Instances per block.
            duration_hours / duration_days: A single target duration.
            min_duration_hours / min_duration_days: Lower bound of a duration range.
            max_duration_hours / max_duration_days: Upper bound of a duration range.
            earliest_start / latest_start: Date (YYYY-MM-DD) or ISO datetime window
                for the block start, threaded to StartDateRange / EndDateRange.
            find_longest: Sweep the full duration ladder (within any range given)
                and surface the longest available block.
            max_workers: Override the parallel fan-out width (Regions at once).

        Returns:
            A consolidated report dict (see keys assembled below).
            ``rejected_probes`` lists any (region, duration) probe EC2 refused,
            and ``skipped_probes`` the longer durations not asked after one.

        Raises:
            CapacityCheckError: EC2 refused every probe, so nothing was
                searched; the message carries EC2's reason(s).
        """
        validation = self.validate_instance_type(instance_type)
        canonical = validation["instance_type"]
        gpus_per_instance = validation["gpu_count"]

        parsed_earliest = blocks.parse_date_input(earliest_start)
        parsed_latest = blocks.parse_date_input(latest_start, through_end_of_day=True)

        durations = blocks.resolve_search_durations(
            duration_hours=blocks.coerce_hours(duration_hours, duration_days),
            min_duration_hours=blocks.coerce_hours(min_duration_hours, min_duration_days),
            max_duration_hours=blocks.coerce_hours(max_duration_hours, max_duration_days),
            find_longest=find_longest,
        )

        if not regions:
            from cli.aws_client import get_aws_client

            aws_client = get_aws_client(self.config)
            stacks = aws_client.discover_regional_stacks()
            regions = list(stacks.keys()) if stacks else [self.config.default_region]

        report: dict[str, Any] = {
            "instance_type": canonical,
            "requested_instance_type": instance_type,
            "valid_instance_type": validation["valid"],
            "known_instance_type": validation["known"],
            "note": validation["note"],
            "instance_count": instance_count,
            "regions_checked": list(regions),
            "durations_probed_hours": durations,
            "durations_probed_days": [blocks.hours_to_days(h) for h in durations],
            "date_window": {
                "earliest_start": parsed_earliest.isoformat() if parsed_earliest else None,
                "latest_start": parsed_latest.isoformat() if parsed_latest else None,
            },
            "offerings_found": 0,
            "offerings": [],
            "ranked": [],
            "best": None,
            "longest": None,
            "regions_with_offerings": [],
            "rejected_probes": [],
            "skipped_probes": [],
        }

        if not validation["valid"]:
            report["recommendation"] = (
                validation["note"]
                or f"'{instance_type}' is not a valid standalone EC2 instance type "
                "for Capacity Blocks."
            )
            return report

        collected: list[dict[str, Any]] = []
        rejected: list[CapacityBlockSearchError] = []
        skipped: list[dict[str, Any]] = []
        answered = 0
        workers = max(1, min(max_workers or _MAX_SEARCH_WORKERS, len(regions)))

        def _sweep(region: str) -> _RegionSweep:
            """Ask one Region for each duration, shortest first, one call at a time.

            EC2 meters the API at 10 calls a Region and one every 6.7 s after
            that, so a Region's durations are not asked at once. When EC2
            refuses a duration's parameters, the longer durations are not
            asked: in December 2026 it refused every duration over 7 days ("The
            duration is not valid"; its search window ended about nine days
            out), and a start or end date it refuses for one duration it
            refuses for every longer one.
            """
            found: list[dict[str, Any]] = []
            errors: list[CapacityBlockSearchError] = []
            answered = 0
            for index, dur in enumerate(durations):
                try:
                    found.extend(
                        self.list_capacity_block_offerings(
                            region,
                            canonical,
                            instance_count=instance_count,
                            duration_hours=dur,
                            earliest_start=parsed_earliest,
                            latest_start=parsed_latest,
                            gpus_per_instance=gpus_per_instance,
                        )
                    )
                except CapacityBlockRequestError as e:
                    # Kept for the report so a probe that searched nothing
                    # never reads as "no offerings".
                    errors.append(e)
                    return _RegionSweep(found, errors, durations[index + 1 :], answered)
                except CapacityBlockSearchError as e:
                    errors.append(e)
                except Exception as e:
                    logger.warning(
                        "Capacity block probe failed for %s in %s (%sh): %s",
                        canonical,
                        region,
                        dur,
                        e,
                    )
                    errors.append(CapacityBlockLookupError(region, dur, type(e).__name__, str(e)))
                else:
                    answered += 1
            return _RegionSweep(found, errors, [], answered)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(_sweep, region): region for region in regions}
            for future in as_completed(futures):
                sweep = future.result()
                collected.extend(sweep.offerings)
                rejected.extend(sweep.errors)
                answered += sweep.answered
                skipped.extend(
                    {"region": futures[future], "duration_hours": dur} for dur in sweep.not_asked
                )

        rejected_probes = [
            e.as_probe() for e in sorted(rejected, key=lambda e: (e.region, e.duration_hours))
        ]
        skipped_probes = sorted(skipped, key=lambda p: (p["region"], p["duration_hours"]))
        if rejected and not answered:
            not_asked = (
                f" {len(skipped_probes)} longer duration probe(s) were not asked after a refusal."
                if skipped_probes
                else ""
            )
            raise CapacityCheckError(
                f"EC2 rejected every Capacity Block probe for {canonical} "
                f"({len(rejected)} across {len(regions)} region(s)); nothing was searched."
                f"{not_asked} {_summarize_rejections(rejected_probes)}"
            )

        unique = blocks.dedupe_offerings(collected)
        ranked = blocks.rank_offerings(unique)
        best = ranked[0] if ranked else None
        longest = blocks.longest_offering(unique)

        report.update(
            {
                "offerings_found": len(unique),
                "offerings": blocks.sort_offerings(unique),
                "ranked": ranked,
                "best": best,
                "longest": longest,
                "regions_with_offerings": sorted({o["region"] for o in unique if o.get("region")}),
                "rejected_probes": rejected_probes,
                "skipped_probes": skipped_probes,
                "recommendation": self._summarize_block_search(
                    canonical,
                    regions,
                    unique,
                    best,
                    longest,
                    validation["note"],
                    rejected=rejected_probes,
                    skipped=skipped_probes,
                ),
            }
        )
        return report

    def check_reservation_availability(
        self,
        instance_type: str,
        min_count: int = 1,
        include_capacity_blocks: bool = True,
        block_duration_hours: int = 24,
        *,
        regions: list[str] | None = None,
        block_duration_days: int | None = None,
        earliest_start: str | datetime | None = None,
        latest_start: str | datetime | None = None,
        max_workers: int | None = None,
    ) -> dict[str, Any]:
        """
        Check if capacity reservations or blocks have available instances.

        Checks both ODCRs (existing reservations) and Capacity Block offerings
        (purchasable guaranteed capacity) for a given instance type, across one
        or many regions queried in parallel.

        Args:
            instance_type: EC2 instance type to check
            min_count: Minimum number of available instances needed
            include_capacity_blocks: Also check Capacity Block offerings
            block_duration_hours: Duration for capacity block search (hours)
            regions: Regions to check in parallel (any regions, not just
                deployed); falls back to the deployed regions when omitted.
            block_duration_days: Block duration in days (overrides hours when set).
            earliest_start / latest_start: Date window for block start
                (StartDateRange / EndDateRange).
            max_workers: Override the parallel fan-out width.

        Returns:
            Dictionary with ODCR availability and capacity block offerings.
            ODCR availability is judged per Region: ``odcr.has_availability``
            means one Region holds ``min_count`` free reserved instances
            (``odcr.by_region`` has each Region's totals), because instances
            of one workload cannot draw on reservations in another Region.
        """
        if regions:
            # A Region named twice would count its reservations twice.
            target_regions = list(dict.fromkeys(regions))
        else:
            from cli.aws_client import get_aws_client

            aws_client = get_aws_client(self.config)
            stacks = aws_client.discover_regional_stacks()
            target_regions = list(stacks.keys()) if stacks else [self.config.default_region]

        effective_duration = blocks.snap_duration_hours(
            blocks.coerce_hours(block_duration_hours, block_duration_days) or 24
        )
        parsed_earliest = blocks.parse_date_input(earliest_start)
        parsed_latest = blocks.parse_date_input(latest_start, through_end_of_day=True)

        def _check_region(
            r: str,
        ) -> tuple[
            list[dict[str, Any]],
            list[dict[str, Any]],
            dict[str, str] | None,
            dict[str, Any] | None,
        ]:
            reservations: list[dict[str, Any]] = []
            refused: dict[str, str] | None = None
            try:
                reservations = self.list_capacity_reservations(r, instance_type=instance_type)
            except (ClientError, BotoCoreError) as e:
                refused = _region_error(r, e)
            region_blocks: list[dict[str, Any]] = []
            block_error: dict[str, Any] | None = None
            if include_capacity_blocks:
                try:
                    region_blocks = self.list_capacity_block_offerings(
                        r,
                        instance_type=instance_type,
                        instance_count=min_count,
                        duration_hours=effective_duration,
                        earliest_start=parsed_earliest,
                        latest_start=parsed_latest,
                    )
                except CapacityBlockSearchError as e:
                    # One Region refusing or failing the search used to escape
                    # the fan-out and discard every other Region's results.
                    block_error = e.as_probe()
            return reservations, region_blocks, refused, block_error

        odcr_results: list[dict[str, Any]] = []
        odcr_errors: list[dict[str, str]] = []
        block_offerings: list[dict[str, Any]] = []
        block_errors: list[dict[str, Any]] = []
        total_available = 0
        total_reserved = 0
        region_totals: list[dict[str, Any]] = []
        free_reservation_counts: dict[str, int] = {}

        workers = max(1, min(max_workers or _MAX_SEARCH_WORKERS, len(target_regions)))
        if len(target_regions) == 1:
            region_results = [_check_region(target_regions[0])]
        else:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                region_results = list(executor.map(_check_region, target_regions))

        for region_name, (reservations, region_blocks, refused, block_error) in zip(
            target_regions, region_results, strict=True
        ):
            block_offerings.extend(region_blocks)
            if block_error is not None:
                block_errors.append(block_error)
            if refused is not None:
                # EC2 refused the listing: the Region's ODCRs are unknown,
                # which must not read as "none there".
                odcr_errors.append(refused)
                continue
            region_available = sum(res["available_instances"] for res in reservations)
            region_reserved = sum(res["total_instances"] for res in reservations)
            region_totals.append(
                {
                    "region": region_name,
                    "reserved_instances": region_reserved,
                    "available_instances": region_available,
                    "has_availability": region_available >= min_count,
                }
            )
            total_available += region_available
            total_reserved += region_reserved
            region_free = [res for res in reservations if res["available_instances"] > 0]
            free_reservation_counts[region_name] = len(region_free)
            odcr_results.extend(region_free)
        _raise_if_every_region_failed("capacity reservation lookup", target_regions, odcr_errors)
        if include_capacity_blocks and target_regions and len(block_errors) == len(target_regions):
            # Nothing was searched anywhere (an instance count EC2 does not
            # sell, say): fail with EC2's reasons, as find-blocks does.
            raise CapacityCheckError(
                "The Capacity Block search searched no Region ("
                + "; ".join(f"{e['region']}: {e['error_code']}: {e['error']}" for e in block_errors)
                + ")"
            )

        block_offerings = blocks.sort_offerings(block_offerings)
        # The first Region with the most free reserved instances.
        best_region = max(region_totals, key=lambda row: row["available_instances"])
        has_odcr = bool(best_region["has_availability"])
        has_blocks = len(block_offerings) > 0

        # Build recommendation
        if has_odcr:
            recommendation = (
                f"ODCR capacity available in {best_region['region']}: "
                f"{best_region['available_instances']} instances across "
                f"{free_reservation_counts[best_region['region']]} reservation(s)"
            )
        elif has_blocks:
            cheapest = min(block_offerings, key=_offering_fee)
            fee_display = cheapest.get("upfront_fee_usd")
            if fee_display is None:
                fee_display = cheapest.get("upfront_fee", "?")
            recommendation = (
                f"No ODCR capacity, but {len(block_offerings)} Capacity Block offering(s) "
                f"available (from ${fee_display} for {effective_duration}h)"
            )
        else:
            recommendation = (
                "No reserved capacity or block offerings found. "
                "Consider on-demand or spot, or request a Capacity Block "
                "for a different duration/region."
            )
        if block_errors:
            recommendation += (
                " The Capacity Block search failed in "
                + ", ".join(e["region"] for e in block_errors)
                + ", so offerings there are unknown."
            )

        return {
            "instance_type": instance_type,
            "min_count_requested": min_count,
            "regions_checked": target_regions,
            "odcr": {
                "total_reserved_instances": total_reserved,
                "total_available_instances": total_available,
                "has_availability": has_odcr,
                "by_region": region_totals,
                "reservations": odcr_results,
                "errors": odcr_errors,
            },
            "capacity_blocks": {
                "offerings_found": len(block_offerings),
                "has_offerings": has_blocks,
                "duration_hours": effective_duration,
                "date_window": {
                    "earliest_start": parsed_earliest.isoformat() if parsed_earliest else None,
                    "latest_start": parsed_latest.isoformat() if parsed_latest else None,
                },
                "offerings": block_offerings,
                "errors": block_errors,
            },
            "recommendation": recommendation,
        }

    def purchase_capacity_block(
        self,
        offering_id: str,
        region: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """
        Purchase a Capacity Block offering by its ID.

        Args:
            offering_id: Capacity Block offering ID (cb-xxx) from list_capacity_block_offerings
            region: AWS region where the offering exists
            dry_run: If True, check the request and the caller's permission
                without purchasing. EC2's dry run does not look the offering
                up: a well-formed ``cb-`` id that no longer (or never) exists
                passes, and only the purchase itself reports it.

        Returns:
            Dictionary with the created capacity reservation details
        """
        ec2 = self._client("ec2", region_name=region)

        if dry_run:
            try:
                # AWS signals an authorized DryRun with DryRunOperation. A
                # normal return violates that protocol and must never fall
                # through to the real purchase call.
                ec2.purchase_capacity_block(
                    CapacityBlockOfferingId=offering_id,
                    InstancePlatform="Linux/UNIX",
                    DryRun=True,
                )
            except ClientError as e:
                error_code = e.response.get("Error", {}).get("Code", "")
                if error_code == "DryRunOperation":
                    return {
                        "success": True,
                        "dry_run": True,
                        "offering_id": offering_id,
                        "region": region,
                        "message": _PURCHASE_DRY_RUN_PASSED,
                    }
                error_msg = e.response.get("Error", {}).get("Message", str(e))
                return {
                    "success": False,
                    "dry_run": True,
                    "offering_id": offering_id,
                    "region": region,
                    "error_code": error_code,
                    "error": error_msg,
                }
            return {
                "success": False,
                "dry_run": True,
                "offering_id": offering_id,
                "region": region,
                "error_code": "DryRunProtocolError",
                "error": "AWS returned normally for a DryRun request; no purchase was attempted.",
            }

        try:
            response = ec2.purchase_capacity_block(
                CapacityBlockOfferingId=offering_id,
                InstancePlatform="Linux/UNIX",
            )

            reservation = response.get("CapacityReservation", {})
            reservation_id = reservation.get("CapacityReservationId", "")
            instance_type = reservation.get("InstanceType", "")
            az = reservation.get("AvailabilityZone", "")
            total = reservation.get("TotalInstanceCount", 0)
            start = reservation.get("StartDate")
            end = reservation.get("EndDate")

            return {
                "success": True,
                "dry_run": False,
                "reservation_id": reservation_id,
                "offering_id": offering_id,
                "instance_type": instance_type,
                "availability_zone": az,
                "region": region,
                "total_instances": total,
                "start_date": start.isoformat() if start else None,
                "end_date": end.isoformat() if end else None,
                "state": reservation.get("State", ""),
            }
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            error_msg = e.response.get("Error", {}).get("Message", str(e))
            return {
                "success": False,
                "dry_run": False,
                "offering_id": offering_id,
                "region": region,
                "error_code": error_code,
                "error": error_msg,
            }

    def create_capacity_reservation(
        self,
        instance_type: str,
        region: str,
        availability_zone: str,
        instance_count: int = 1,
        *,
        instance_platform: str = "Linux/UNIX",
        tenancy: str = "default",
        instance_match_criteria: str = "open",
        end_date: str | datetime | None = None,
        ebs_optimized: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Create a new On-Demand Capacity Reservation (ODCR).

        The ODCR counterpart to :meth:`purchase_capacity_block`: it reserves
        On-Demand capacity for an instance type in a specific Availability Zone.
        Unlike a Capacity Block (a fixed-term block bought by offering id), an ODCR
        is open-ended by default and billed at the On-Demand rate until cancelled.
        Friendly instance-type aliases are normalized (``p6-b200`` ->
        ``p6-b200.48xlarge``).

        Args:
            instance_type: EC2 instance type or friendly alias.
            region: AWS region.
            availability_zone: Target AZ (e.g. us-east-1a).
            instance_count: Number of instances to reserve.
            instance_platform: Platform/OS (default "Linux/UNIX").
            tenancy: "default" or "dedicated".
            instance_match_criteria: "open" (any matching instance) or "targeted".
            end_date: Optional end date (ISO string or datetime). When set the
                reservation is "limited" and auto-releases then; omit for
                "unlimited".
            ebs_optimized: Reserve EBS-optimized capacity.
            dry_run: Check the request's shape and the caller's permission
                without creating (no cost). EC2's dry run does not check the
                Availability Zone or whether capacity is available; only the
                real request does.

        Returns:
            Dict with the created reservation's details, or an error payload.
        """
        validation = self.validate_instance_type(instance_type)
        canonical = validation["instance_type"]
        if not validation["valid"]:
            return {
                "success": False,
                "dry_run": dry_run,
                "instance_type": canonical,
                "region": region,
                "error_code": "InvalidInstanceType",
                "error": (
                    validation["note"] or f"'{instance_type}' is not a valid EC2 instance type."
                ),
            }

        ec2 = self._client("ec2", region_name=region)
        parsed_end = blocks.parse_date_input(end_date)
        api_kwargs: dict[str, Any] = {
            "InstanceType": canonical,
            "InstancePlatform": instance_platform,
            "AvailabilityZone": availability_zone,
            "InstanceCount": instance_count,
            "Tenancy": tenancy,
            "InstanceMatchCriteria": instance_match_criteria,
            "EbsOptimized": ebs_optimized,
        }
        if parsed_end is not None:
            api_kwargs["EndDate"] = parsed_end
            api_kwargs["EndDateType"] = "limited"
        else:
            api_kwargs["EndDateType"] = "unlimited"

        if dry_run:
            try:
                ec2.create_capacity_reservation(DryRun=True, **api_kwargs)
            except ClientError as e:
                error_code = e.response.get("Error", {}).get("Code", "")
                if error_code == "DryRunOperation":
                    return {
                        "success": True,
                        "dry_run": True,
                        "instance_type": canonical,
                        "availability_zone": availability_zone,
                        "region": region,
                        "instance_count": instance_count,
                        "message": _CREATE_DRY_RUN_PASSED,
                    }
                error_msg = e.response.get("Error", {}).get("Message", str(e))
                return {
                    "success": False,
                    "dry_run": True,
                    "instance_type": canonical,
                    "region": region,
                    "error_code": error_code,
                    "error": error_msg,
                }
            return {
                "success": False,
                "dry_run": True,
                "instance_type": canonical,
                "availability_zone": availability_zone,
                "region": region,
                "instance_count": instance_count,
                "error_code": "DryRunProtocolError",
                "error": "AWS returned normally for a DryRun request; no reservation was created.",
            }

        try:
            response = ec2.create_capacity_reservation(**api_kwargs)
            cr = response.get("CapacityReservation", {})
            return {
                "success": True,
                "dry_run": False,
                "reservation_id": cr.get("CapacityReservationId", ""),
                "instance_type": cr.get("InstanceType", canonical),
                "availability_zone": cr.get("AvailabilityZone", availability_zone),
                "region": region,
                "total_instances": cr.get("TotalInstanceCount", instance_count),
                "available_instances": cr.get("AvailableInstanceCount"),
                "state": cr.get("State", ""),
                "tenancy": cr.get("Tenancy", tenancy),
                "instance_match_criteria": cr.get("InstanceMatchCriteria", instance_match_criteria),
                "start_date": cr["StartDate"].isoformat() if cr.get("StartDate") else None,
                "end_date": cr["EndDate"].isoformat() if cr.get("EndDate") else None,
                "end_date_type": cr.get("EndDateType"),
            }
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            error_msg = e.response.get("Error", {}).get("Message", str(e))
            return {
                "success": False,
                "dry_run": False,
                "instance_type": canonical,
                "region": region,
                "error_code": error_code,
                "error": error_msg,
            }

    def cancel_capacity_reservation(
        self,
        reservation_id: str,
        region: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Cancel an On-Demand Capacity Reservation by id.

        Releases reserved capacity so it stops incurring On-Demand charges. Only
        ODCRs can be cancelled this way; a Capacity Block runs for its fixed term.
        Cancelling does not terminate instances already running against the
        reservation — they simply revert to normal On-Demand billing.

        Args:
            reservation_id: Capacity Reservation id (cr-...).
            region: AWS region where the reservation exists.
            dry_run: Check the caller's permission without cancelling. EC2's
                dry run does not look the reservation up; an id that does not
                exist passes.

        Returns:
            Dict describing the outcome.
        """
        ec2 = self._client("ec2", region_name=region)

        if dry_run:
            try:
                ec2.cancel_capacity_reservation(CapacityReservationId=reservation_id, DryRun=True)
            except ClientError as e:
                error_code = e.response.get("Error", {}).get("Code", "")
                if error_code == "DryRunOperation":
                    return {
                        "success": True,
                        "dry_run": True,
                        "reservation_id": reservation_id,
                        "region": region,
                        "message": _CANCEL_DRY_RUN_PASSED,
                    }
                error_msg = e.response.get("Error", {}).get("Message", str(e))
                return {
                    "success": False,
                    "dry_run": True,
                    "reservation_id": reservation_id,
                    "region": region,
                    "error_code": error_code,
                    "error": error_msg,
                }
            return {
                "success": False,
                "dry_run": True,
                "reservation_id": reservation_id,
                "region": region,
                "error_code": "DryRunProtocolError",
                "error": "AWS returned normally for a DryRun request; no reservation was cancelled.",
            }

        try:
            response = ec2.cancel_capacity_reservation(CapacityReservationId=reservation_id)
            return {
                "success": bool(response.get("Return", True)),
                "dry_run": False,
                "reservation_id": reservation_id,
                "region": region,
                "message": f"Capacity reservation {reservation_id} cancelled.",
            }
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            error_msg = e.response.get("Error", {}).get("Message", str(e))
            return {
                "success": False,
                "dry_run": False,
                "reservation_id": reservation_id,
                "region": region,
                "error_code": error_code,
                "error": error_msg,
            }

    def recommend_region_for_job(
        self,
        gpu_required: bool = False,
        min_gpus: int = 0,
        instance_type: str | None = None,
        gpu_count: int = 0,
        *,
        backend: str = "eks",
        data: Sequence[DataInput] | None = None,
        data_weight: float = DEFAULT_DATA_WEIGHT,
    ) -> dict[str, Any]:
        """
        Recommend the optimal region for job placement.

        Delegates to MultiRegionCapacityChecker for cross-region analysis.

        Args:
            gpu_required: Whether the job requires GPUs
            min_gpus: Minimum number of GPUs required
            instance_type: Specific instance type for workload-aware scoring
            gpu_count: Number of GPUs required
            backend: ``eks`` (default), or ``hyperpod`` / ``pcs`` to rank only
                the Regions running that backend on its own capacity
            data: The job's input data, which the EKS ranking weighs
            data_weight: How much the input data counts against capacity

        Returns:
            Dictionary with recommended region and justification
        """
        from .multi_region import MultiRegionCapacityChecker

        checker = MultiRegionCapacityChecker(self.config)
        return checker.recommend_region_for_job(
            gpu_required,
            min_gpus,
            instance_type=instance_type,
            gpu_count=gpu_count,
            backend=backend,
            data=data,
            data_weight=data_weight,
        )


def get_capacity_checker(config: GCOConfig | None = None) -> CapacityChecker:
    """Get a configured capacity checker instance."""
    return CapacityChecker(config)
