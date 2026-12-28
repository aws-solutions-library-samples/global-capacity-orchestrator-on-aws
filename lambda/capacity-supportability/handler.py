"""Scheduled EC2 Capacity Manager supportability collector.

This Lambda is self-contained: it has no import path into the GCO CLI.  It
collects exact-amount On-Demand pair scores, writes successful observations,
and advances a complete-snapshot pointer only after every planned call and
write succeeds.  A Region whose Availability Zone discovery fails does not stop
collection elsewhere, but that run fails and leaves the pointer unchanged.
Readers never call Capacity Manager.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import botocore
from boto3.dynamodb.conditions import Key
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``lambda_handler`` -> ``diagrams/code_diagrams/lambda/capacity-supportability/handler.lambda_handler.html``
#     (PNG: ``diagrams/code_diagrams/lambda/capacity-supportability/handler.lambda_handler.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


logger = logging.getLogger(__name__)

STATUS_PK = "_supportability-status"
LEDGER_PK = "_supportability-ledger"
LOCK_PK = "_supportability-lock"
SNAPSHOT_PREFIX = "_supportability"
OBSERVATION_PREFIX = "_supportability-obs"
KNOWN_SCORES = frozenset({"high", "medium", "low", "unsupported"})
THROTTLE_CODES = frozenset(
    {"RequestLimitExceeded", "Throttling", "ThrottlingException", "TooManyRequestsException"}
)
IAM_CODES = frozenset(
    {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "AuthFailure"}
)
# Known authorization/entitlement denials are durable: the same request will
# keep failing until the account, role, or subscription changes. Everything
# else (5xx, throttling-shaped unknowns, invalid requests, future codes) is
# transient and must not suppress collection for 24 hours.
ENTITLEMENT_CODES = frozenset(
    {
        "NotEntitled",
        "NotEntitledException",
        "OptInRequired",
        "SubscriptionRequiredException",
    }
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError, AttributeError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _canonical(request: Mapping[str, Any]) -> str:
    return json.dumps(request, sort_keys=True, separators=(",", ":"))


def _config_id(request: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical(request).encode()).hexdigest()[:12]


def _snapshot_pk(market: str, instance_type: str, region: str) -> str:
    return f"{SNAPSHOT_PREFIX}#{market}#{instance_type}#{region}"


def _observation_pk(market: str, instance_type: str, region: str) -> str:
    return f"{OBSERVATION_PREFIX}#{market}#{instance_type}#{region}"


def _snapshot_sk(snapshot_id: str, amount: int) -> str:
    return f"snap#{snapshot_id}#{amount:06d}"


def _observation_sk(observed_at: str, amount: int) -> str:
    return f"at#{observed_at}#{amount:06d}"


def _score_state(value: Any) -> dict[str, Any]:
    if value in KNOWN_SCORES:
        return {"state": "observed", "score": value}
    return {"state": "unknown_service_value", "raw_service_value": value}


def build_plan(
    *,
    instance_types: list[str],
    az_ids_by_region: Mapping[str, list[str]],
    amounts: list[int],
    market: str = "on-demand",
) -> dict[str, Any]:
    """Build the stable sorted plan used by the collector."""
    types = sorted(set(instance_types))
    requests: list[dict[str, Any]] = []
    request_regions: list[str] = []
    for amount in sorted(set(amounts)):
        for region in sorted(az_ids_by_region):
            az_ids = sorted(set(az_ids_by_region[region]))
            if len(az_ids) > 10:
                raise ValueError(
                    f"{region} has {len(az_ids)} selected standard Availability Zones; "
                    "the v1 storage shape supports at most 10 per run"
                )
            if not az_ids or not types:
                continue
            for az_start in range(0, len(az_ids), 10):
                az_chunk = az_ids[az_start : az_start + 10]
                type_chunk_size = min(50, 100 // len(az_chunk))
                for type_start in range(0, len(types), type_chunk_size):
                    type_chunk = types[type_start : type_start + type_chunk_size]
                    requests.append(
                        {
                            "MarketType": market,
                            "CapacityAmount": amount,
                            "CapacityUnit": "instances",
                            "CapacityAvailabilityZoneIds": list(az_chunk),
                            "InstanceTypes": list(type_chunk),
                        }
                    )
                    request_regions.append(region)
    digest = hashlib.sha256(
        "\n".join(_canonical(request) for request in requests).encode()
    ).hexdigest()
    return {
        "requests": requests,
        "request_regions": request_regions,
        "plan_digest": digest,
        "planned_calls": len(requests) + 1,
    }


def _query(table: Any, **kwargs: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while True:
        response = table.query(**kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            return items
        kwargs["ExclusiveStartKey"] = last_key


def _read_status(table: Any) -> dict[str, Any]:
    items = _query(
        table,
        KeyConditionExpression=Key("pk").eq(STATUS_PK) & Key("sk").eq("latest"),
    )
    return items[0] if items else {}


def _read_ledger(table: Any) -> list[datetime]:
    items = _query(
        table,
        KeyConditionExpression=Key("pk").eq(LEDGER_PK) & Key("sk").eq("current"),
    )
    if not items:
        return []
    parsed: list[datetime] = []
    for value in items[0].get("attempts", []):
        try:
            parsed.append(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
        except ValueError:
            continue
    return parsed


def _write_ledger(table: Any, attempts: list[datetime], now: datetime) -> None:
    table.put_item(
        Item={
            "pk": LEDGER_PK,
            "sk": "current",
            "attempts": [_iso(value) for value in attempts],
            "ttl": int((now + timedelta(days=1)).timestamp()),
        }
    )


def _write_status(table: Any, status: Mapping[str, Any]) -> None:
    table.put_item(Item={"pk": STATUS_PK, "sk": "latest", **status})


def _acquire_lock(table: Any, now: datetime, run_id: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        table.put_item(
            Item={
                "pk": LOCK_PK,
                "sk": "active",
                "owner": run_id,
                "expires_at": _iso(now + timedelta(minutes=6)),
                "ttl": int((now + timedelta(days=1)).timestamp()),
            },
            ConditionExpression=(
                "attribute_not_exists(pk) OR attribute_not_exists(expires_at) OR expires_at < :now"
            ),
            ExpressionAttributeValues={":now": _iso(now)},
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def _region_is_opted_in(client: Any, region: str) -> tuple[bool, str | None]:
    """Authoritative opt-in pre-check; lookup failures fail open to polling."""
    try:
        response = client.describe_regions(AllRegions=True, RegionNames=[region])
    except Exception as exc:  # fail open: polling must not become missing capacity
        return True, f"describe_regions_failed:{type(exc).__name__}"
    for entry in response.get("Regions", []):
        if entry.get("RegionName") == region and entry.get("OptInStatus") == "not-opted-in":
            return False, "not-opted-in"
    return True, None


def _discover_azs(client: Any, region: str) -> tuple[list[str], str | None]:
    opted_in, note = _region_is_opted_in(client, region)
    if not opted_in:
        return [], note
    response = client.describe_availability_zones(
        Filters=[
            {"Name": "zone-type", "Values": ["availability-zone"]},
            {"Name": "state", "Values": ["available"]},
        ]
    )
    zones = [
        entry
        for entry in response.get("AvailabilityZones", [])
        if entry.get("ZoneId")
        and entry.get("ZoneType", "availability-zone") == "availability-zone"
        and entry.get("State", "available") == "available"
    ]
    # Capacity Manager rejects a whole request that names a zone outside the
    # Region's first zone group, such as use1-az7 in us-east-1-zg-2.
    # shortcut: the API cannot list the zones it scores, so revisit this filter
    # if Capacity Manager starts accepting another zone group.
    group = f"{region}-zg-1"
    az_ids = sorted({entry["ZoneId"] for entry in zones if entry.get("GroupName", group) == group})
    excluded = sorted({entry["ZoneId"] for entry in zones} - set(az_ids))
    if excluded:
        logger.warning(
            "Not scoring Availability Zones outside zone group %s: %s",
            group,
            ", ".join(excluded),
        )
    return az_ids, note


def _discover_regions(
    ec2_factory: Callable[[str], Any], regions: list[str]
) -> tuple[dict[str, list[str]], dict[str, str], dict[str, str]]:
    """Return AZ IDs, skip notes and discovery errors, each keyed by Region.

    An AWS error in one Region is recorded and the other Regions are still read.
    """
    az_ids_by_region: dict[str, list[str]] = {}
    skipped: dict[str, str] = {}
    errors: dict[str, str] = {}
    for region in regions:
        try:
            az_ids, note = _discover_azs(_normal_client(ec2_factory, region), region)
        except (BotoCoreError, ClientError) as exc:
            logger.warning("Availability Zone discovery failed in %s: %s", region, exc)
            errors[region] = (
                exc.response.get("Error", {}).get("Code", "Unknown")
                if isinstance(exc, ClientError)
                else type(exc).__name__
            )
            continue
        if az_ids:
            az_ids_by_region[region] = az_ids
        if note:
            skipped[region] = note
    return az_ids_by_region, skipped, errors


def _config_from_env() -> dict[str, Any]:
    return {
        "table": _env("CAPACITY_HISTORY_TABLE_NAME", "gco-capacity-history"),
        "home_region": _env("HOME_REGION", "us-east-2"),
        "regions": [value for value in _env("COLLECTION_REGIONS", "").split(",") if value],
        "instance_types": [value for value in _env("WATCH_INSTANCE_TYPES", "").split(",") if value],
        "amounts": [int(value) for value in _env("AMOUNTS", "1,4").split(",") if value.strip()],
        "max_calls_per_hour": _env_int("MAX_CALLS_PER_HOUR", 40),
        "poll_interval_minutes": _env_int("POLL_INTERVAL_MINUTES", 60),
        "retention_days": _env_int("RETENTION_DAYS", 90),
    }


def _trailing_attempts(attempts: list[datetime], now: datetime) -> list[datetime]:
    cutoff = now - timedelta(minutes=60)
    return [attempt for attempt in attempts if attempt > cutoff]


def _record_attempt(table: Any, attempts: list[datetime], at: datetime) -> None:
    """Persist one ledger entry stamped with the time of the call itself."""
    attempts.append(at)
    _write_ledger(table, attempts, at)


def _status_counters(
    table: Any, config: Mapping[str, Any], now: datetime, calls_made: int
) -> dict[str, Any]:
    """Current-run counters plus the trailing-hour ledger read at write time."""
    return {
        "calls_made": calls_made,
        "calls_last_hour": len(_trailing_attempts(_read_ledger(table), now)),
        "max_calls_per_hour": int(config["max_calls_per_hour"]),
    }


def _set_failure(
    table: Any,
    now: datetime,
    reason: str,
    *,
    config: Mapping[str, Any],
    calls_made: int,
    status: str | None = None,
    dormant_until: datetime | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge a status update and always refresh this run's counters and cap."""
    existing = _read_status(table)
    item = {
        **existing,
        "status": status or reason,
        "reason": reason,
        "last_attempt_at": _iso(now),
        "botocore_version": botocore.__version__,
    }
    if dormant_until is not None:
        item["dormant_until"] = _iso(dormant_until)
    else:
        item.pop("dormant_until", None)
    item.pop("discovery_errors", None)
    if extra:
        item.update(extra)
    item.update(_status_counters(table, config, now, calls_made))
    _write_status(table, item)
    return item


def _discovery_failure(
    table: Any,
    now: datetime,
    errors: Mapping[str, str],
    run_id: str,
    *,
    config: Mapping[str, Any],
    calls_made: int,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Fail the run, naming the Regions; the pointer stays and nothing goes dormant."""
    _set_failure(
        table,
        now,
        "region_discovery_failed",
        status="failed",
        config=config,
        calls_made=calls_made,
        extra={**(extra or {}), "discovery_errors": dict(errors)},
    )
    return {
        "status": "failed",
        "reason": "region_discovery_failed",
        "discovery_errors": dict(errors),
        "run_id": run_id,
    }


def _observation_item(
    *,
    config: Mapping[str, Any],
    region: str,
    instance_type: str,
    amount: int,
    observed_at: str,
    valid_until: str,
    score_map: Mapping[str, dict[str, Any]],
    request: Mapping[str, Any],
    request_id: str | None,
    run_id: str,
    plan_digest: str,
    now: datetime,
) -> dict[str, Any]:
    return {
        "pk": _observation_pk("on-demand", instance_type, region),
        "sk": _observation_sk(observed_at, amount),
        "scored_instance_type": instance_type,
        "region": region,
        "market": "on-demand",
        "amount": amount,
        "unit": "instances",
        "observed_at": observed_at,
        "valid_until": valid_until,
        "home_region": config["home_region"],
        "request_id": request_id,
        "requests": [request_id] if request_id else [],
        "request_shape": request,
        "config_id": _config_id(request),
        "plan_digest": plan_digest,
        "run_id": run_id,
        "scores": dict(score_map),
        "schema_version": 1,
        "ttl": int((now + timedelta(days=int(config["retention_days"]))).timestamp()),
    }


def _candidate_item(
    *,
    observation: Mapping[str, Any],
    snapshot_id: str,
    observed_at: str,
) -> dict[str, Any]:
    amount = int(observation["amount"])
    return {
        **observation,
        "pk": _snapshot_pk(
            "on-demand", str(observation["scored_instance_type"]), str(observation["region"])
        ),
        "sk": _snapshot_sk(snapshot_id, amount),
        "snapshot_id": snapshot_id,
        "observed_at": observed_at,
    }


def _normal_client(ec2_factory: Callable[[str], Any], region: str) -> Any:
    return ec2_factory(region)


def _record_duplicate_delivery(
    table: Any, now: datetime, run_id: str, config: Mapping[str, Any]
) -> None:
    """Note a lock loser without touching the winner's status or pointer."""
    table.put_item(
        Item={
            "pk": STATUS_PK,
            "sk": "duplicate_delivery",
            "last_duplicate_delivery_at": _iso(now),
            "run_id": run_id,
            "calls_made": 0,
            "calls_last_hour": len(_trailing_attempts(_read_ledger(table), now)),
            "max_calls_per_hour": int(config["max_calls_per_hour"]),
            "ttl": int((now + timedelta(days=1)).timestamp()),
        }
    )


def run(
    event: Mapping[str, Any],
    *,
    table: Any,
    ec2_factory: Callable[[str], Any],
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    _run_state: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Execute one collector run; injectable boundaries keep it unit-testable.

    ``now`` is the run start (observation time).  ``clock`` supplies the time
    of each individual Capacity Manager attempt for the hourly ledger; it
    defaults to the wall clock, or to ``now`` when only ``now`` is injected.
    ``_run_state`` lets the Lambda entrypoint report calls made before an
    unexpected failure; it is updated as each attempt is recorded.
    """
    if clock is None:
        clock = _utc_now if now is None else (lambda fixed=now: fixed)
    now = now or clock()
    config = _config_from_env()
    run_id = str(uuid.uuid4())
    if _run_state is None:
        _run_state = {}
    _run_state["calls_made"] = 0
    if not _acquire_lock(table, now, run_id):
        _record_duplicate_delivery(table, now, run_id, config)
        return {"status": "duplicate_delivery", "run_id": run_id}

    status = _read_status(table)
    home_client = _normal_client(ec2_factory, str(config["home_region"]))
    capability = hasattr(home_client, "get_capacity_manager_supportability_scores") and hasattr(
        home_client, "get_capacity_manager_attributes"
    )
    dormant_until = _parse_iso(status.get("dormant_until", ""))
    if dormant_until and not event.get("force"):
        # Stay quiet until the dormant period ends, then probe once. A collector
        # rebuilt with a newer SDK recovers at once: that check makes no call.
        sdk_rebuilt = status.get("status") == "sdk_too_old" and capability
        if dormant_until > now and not sdk_rebuilt:
            return {"status": str(status.get("status")), "run_id": run_id}
        return _recover(
            table,
            home_client,
            status,
            now,
            capability,
            config,
            clock,
            _run_state,
            ec2_factory,
        )

    if not capability:
        _set_failure(
            table,
            now,
            "sdk_too_old",
            config=config,
            calls_made=0,
            dormant_until=now + timedelta(hours=24),
            extra={"collector_version": "1"},
        )
        return {"status": "sdk_too_old", "run_id": run_id}

    az_ids_by_region, skipped, discovery_errors = _discover_regions(ec2_factory, config["regions"])
    plan = build_plan(
        instance_types=config["instance_types"],
        az_ids_by_region=az_ids_by_region,
        amounts=config["amounts"],
    )
    if discovery_errors and not plan["requests"]:
        # Nothing to score: never publish an empty snapshot over a good one.
        return _discovery_failure(
            table,
            now,
            discovery_errors,
            run_id,
            config=config,
            calls_made=0,
            extra={"regions_skipped": skipped},
        )
    attempts = _trailing_attempts(_read_ledger(table), clock())
    remaining = int(config["max_calls_per_hour"]) - len(attempts)
    if plan["planned_calls"] > remaining:
        _set_failure(
            table,
            now,
            "scope_exceeds_budget",
            config=config,
            calls_made=0,
            extra={
                "planned_calls": plan["planned_calls"],
                "plan_digest": plan["plan_digest"],
                "regions_skipped": skipped,
                "discovery_errors": discovery_errors,
                "amounts": config["amounts"],
                "collection_regions": config["regions"],
            },
        )
        return {
            "status": "scope_exceeds_budget",
            "planned_calls": plan["planned_calls"],
            "calls_last_hour": len(attempts),
            "run_id": run_id,
        }

    _record_attempt(table, attempts, clock())
    run_calls = 1
    _run_state["calls_made"] = 1
    try:
        attributes = home_client.get_capacity_manager_attributes()
    except ClientError as exc:
        return _client_error_status(table, now, exc, run_id, config=config, calls_made=run_calls)
    organizations_access = attributes.get("OrganizationsAccess")
    if attributes.get("CapacityManagerStatus") != "enabled":
        _set_failure(
            table,
            now,
            "not_enabled",
            config=config,
            calls_made=run_calls,
            dormant_until=now + timedelta(hours=24),
            extra={
                "planned_calls": plan["planned_calls"],
                "organizations_access": organizations_access,
                "discovery_errors": discovery_errors,
            },
        )
        return {"status": "not_enabled", "run_id": run_id}

    observed_at = _iso(now)
    valid_until = _iso(now + timedelta(minutes=2 * int(config["poll_interval_minutes"])))
    observations: list[dict[str, Any]] = []
    response_partial_count = 0
    complete = True
    failure: dict[str, Any] | None = None

    for request, region in zip(plan["requests"], plan["request_regions"], strict=True):
        if len(_trailing_attempts(attempts, clock())) >= int(config["max_calls_per_hour"]):
            complete = False
            failure = {"status": "over_budget", "reason": "over_budget"}
            break
        _record_attempt(table, attempts, clock())
        run_calls += 1
        _run_state["calls_made"] = run_calls
        try:
            # Scores are an account-level Capacity Manager API served from the
            # home Region; regional clients are only for AZ/Region discovery.
            response = home_client.get_capacity_manager_supportability_scores(**request)
        except ClientError as exc:
            failure = _client_error_failure(exc)
            complete = False
            if failure["status"] in {"iam_access_denied", "denied_or_not_entitled"}:
                failure["dormant_until"] = now + timedelta(hours=24)
            break
        score_entries = response.get("CapacityManagerSupportabilityScores")
        if not isinstance(score_entries, list):
            raise ValueError("malformed CapacityManagerSupportabilityScores response")
        score_map = {
            (entry.get("AvailabilityZoneId"), entry.get("InstanceType")): entry.get("Score")
            for entry in score_entries
        }
        request_id = (response.get("ResponseMetadata") or {}).get("RequestId")
        for instance_type in request["InstanceTypes"]:
            states: dict[str, dict[str, Any]] = {}
            for az_id in request["CapacityAvailabilityZoneIds"]:
                key = (az_id, instance_type)
                if key not in score_map:
                    states[az_id] = {"state": "missing_from_response"}
                    response_partial_count += 1
                else:
                    states[az_id] = _score_state(score_map[key])
            observation = _observation_item(
                config=config,
                region=region,
                instance_type=instance_type,
                amount=int(request["CapacityAmount"]),
                observed_at=observed_at,
                valid_until=valid_until,
                score_map=states,
                request=request,
                request_id=request_id,
                run_id=run_id,
                plan_digest=plan["plan_digest"],
                now=now,
            )
            table.put_item(Item=observation)
            observations.append(observation)

    if not complete:
        assert failure is not None
        extra = {
            "planned_calls": plan["planned_calls"],
            "calls_made": run_calls,
            "calls_last_hour": len(_trailing_attempts(attempts, clock())),
            "plan_digest": plan["plan_digest"],
            "regions_skipped": skipped,
            "discovery_errors": discovery_errors,
            "organizations_access": organizations_access,
            "response_partial_count": response_partial_count,
        }
        _set_failure(
            table,
            now,
            str(failure["reason"]),
            config=config,
            calls_made=run_calls,
            status=str(failure["status"]),
            dormant_until=failure.get("dormant_until"),
            extra=extra,
        )
        return {"status": failure["status"], "run_id": run_id}

    if discovery_errors:
        # Healthy Regions' observations are written above; readers keep the
        # last complete snapshot until every Region can be discovered again.
        return _discovery_failure(
            table,
            now,
            discovery_errors,
            run_id,
            config=config,
            calls_made=run_calls,
            extra={
                "planned_calls": plan["planned_calls"],
                "plan_digest": plan["plan_digest"],
                "regions_skipped": skipped,
                "organizations_access": organizations_access,
                "response_partial_count": response_partial_count,
            },
        )

    snapshot_id = uuid.uuid4().hex
    for observation in observations:
        table.put_item(
            Item=_candidate_item(
                observation=observation, snapshot_id=snapshot_id, observed_at=observed_at
            )
        )

    existing = _read_status(table)
    status_item = {
        **existing,
        "status": "complete",
        "reason": None,
        "last_attempt_at": _iso(now),
        "last_success_at": observed_at,
        "latest_complete_snapshot_id": snapshot_id,
        "latest_complete_at": observed_at,
        "home_region": config["home_region"],
        "organizations_access": organizations_access,
        "botocore_version": botocore.__version__,
        "collector_version": "1",
        "planned_calls": plan["planned_calls"],
        "calls_made": run_calls,
        "calls_last_hour": len(_trailing_attempts(attempts, clock())),
        "max_calls_per_hour": int(config["max_calls_per_hour"]),
        "plan_digest": plan["plan_digest"],
        "config_digest": hashlib.sha256(
            _canonical(
                {
                    "home_region": config["home_region"],
                    "regions": config["regions"],
                    "amounts": config["amounts"],
                    "instance_types": config["instance_types"],
                }
            ).encode()
        ).hexdigest(),
        "regions_skipped": skipped,
        "response_partial_count": response_partial_count,
        "request_errors": [],
        "discovery_errors": {},
        "amounts": config["amounts"],
        "collection_regions": config["regions"],
    }
    status_item.pop("dormant_until", None)
    _write_status(table, status_item)
    return {
        "status": "complete",
        "snapshot_id": snapshot_id,
        "planned_calls": plan["planned_calls"],
        "observations": len(observations),
        "response_partial_count": response_partial_count,
        "run_id": run_id,
    }


def _client_error_failure(exc: ClientError) -> dict[str, Any]:
    code = exc.response.get("Error", {}).get("Code", "Unknown")
    if (
        code in THROTTLE_CODES
        or exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 429
    ):
        return {"status": "throttled", "reason": code}
    if code in IAM_CODES:
        return {"status": "iam_access_denied", "reason": code}
    if code in ENTITLEMENT_CODES:
        return {"status": "denied_or_not_entitled", "reason": code}
    return {"status": "failed", "reason": code}


def _client_error_status(
    table: Any,
    now: datetime,
    exc: ClientError,
    run_id: str,
    *,
    config: Mapping[str, Any],
    calls_made: int,
) -> dict[str, Any]:
    failure = _client_error_failure(exc)
    dormant = (
        now + timedelta(hours=24)
        if failure["status"] in {"iam_access_denied", "denied_or_not_entitled"}
        else None
    )
    _set_failure(
        table,
        now,
        str(failure["reason"]),
        config=config,
        calls_made=calls_made,
        status=str(failure["status"]),
        dormant_until=dormant,
    )
    return {"status": failure["status"], "run_id": run_id}


def _recover(
    table: Any,
    home_client: Any,
    status: Mapping[str, Any],
    now: datetime,
    capability: bool,
    config: Mapping[str, Any],
    clock: Callable[[], datetime],
    run_state: dict[str, int],
    ec2_factory: Callable[[str], Any],
) -> dict[str, Any]:
    """Low-cost recovery probe, run when a durable state's dormant period ends."""
    state = status.get("status")
    attempts = _trailing_attempts(_read_ledger(table), clock())

    def counters(calls_made: int) -> None:
        run_state["calls_made"] = calls_made

    if state == "sdk_too_old":
        counters(0)
        if capability:
            _set_failure(table, now, "sdk_recovered", status="ready", config=config, calls_made=0)
        else:
            _set_failure(
                table,
                now,
                "sdk_too_old",
                config=config,
                calls_made=0,
                dormant_until=now + timedelta(hours=24),
            )
        return {"status": "sdk_too_old" if not capability else "sdk_recovered"}

    if state == "not_enabled":
        try:
            _record_attempt(table, attempts, clock())
            counters(1)
            attributes = home_client.get_capacity_manager_attributes()
        except ClientError as exc:
            return _client_error_status(
                table,
                now,
                exc,
                "recovery",
                config=config,
                calls_made=run_state["calls_made"],
            )
        if attributes.get("CapacityManagerStatus") == "enabled":
            _set_failure(table, now, "recovered", status="ready", config=config, calls_made=1)
            return {"status": "recovered"}
        _set_failure(
            table,
            now,
            "not_enabled",
            config=config,
            calls_made=1,
            dormant_until=now + timedelta(hours=24),
        )
        return {"status": "not_enabled"}

    # The probe pair comes from the configured plan in the home Region, never a
    # hardcoded pair, so a recovered account is probed against what it collects.
    home_region = str(config["home_region"])
    home_azs, _, discovery_errors = _discover_regions(ec2_factory, [home_region])
    if discovery_errors:
        return _discovery_failure(
            table, now, discovery_errors, "recovery", config=config, calls_made=0
        )
    probe_azs = home_azs.get(home_region, [])
    probe_az = probe_azs[0] if probe_azs else None
    probe_types = sorted(set(config["instance_types"]))
    calls_made = 0
    try:
        _record_attempt(table, attempts, clock())
        calls_made = 1
        counters(1)
        home_client.get_capacity_manager_attributes()
        if probe_az and probe_types:
            _record_attempt(table, attempts, clock())
            calls_made = 2
            counters(2)
            home_client.get_capacity_manager_supportability_scores(
                MarketType="on-demand",
                CapacityAmount=int(sorted(config["amounts"])[0]),
                CapacityUnit="instances",
                CapacityAvailabilityZoneIds=[probe_az],
                InstanceTypes=[probe_types[0]],
                DryRun=True,
            )
        elif state in {"iam_access_denied", "denied_or_not_entitled"}:
            # Attributes says nothing about scoring permission.  If the normal
            # plan still has scoring calls but no home-Region probe pair can be
            # built, keep the denial and its dormancy instead of clearing them.
            az_ids_by_region: dict[str, list[str]] = {}
            if config["regions"] and config["instance_types"] and config["amounts"]:
                # The home Region has no AZ to add: with one, and configured types,
                # the probe above would have run.
                others = [region for region in config["regions"] if region != home_region]
                az_ids_by_region, _, discovery_errors = _discover_regions(ec2_factory, others)
            plan = build_plan(
                instance_types=config["instance_types"],
                az_ids_by_region=az_ids_by_region,
                amounts=config["amounts"],
            )
            if plan["requests"]:
                _set_failure(
                    table,
                    now,
                    str(status.get("reason") or state),
                    status=str(state),
                    config=config,
                    calls_made=calls_made,
                    dormant_until=now + timedelta(hours=24),
                )
                return {"status": str(state)}
            if discovery_errors:
                return _discovery_failure(
                    table,
                    now,
                    discovery_errors,
                    "recovery",
                    config=config,
                    calls_made=calls_made,
                )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "DryRunOperation":
            return _client_error_status(
                table,
                now,
                exc,
                "recovery",
                config=config,
                calls_made=calls_made,
            )
    _set_failure(table, now, "recovered", status="ready", config=config, calls_made=calls_made)
    return {"status": "recovered"}


def lambda_handler(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entrypoint."""
    config = _config_from_env()
    table = boto3.resource("dynamodb").Table(str(config["table"]))
    retry_config = Config(retries={"total_max_attempts": 1, "mode": "standard"})
    clients: dict[str, Any] = {}

    def ec2_factory(region: str) -> Any:
        if region not in clients:
            clients[region] = boto3.client("ec2", region_name=region, config=retry_config)
        return clients[region]

    run_state: dict[str, int] = {}
    try:
        return run(event or {}, table=table, ec2_factory=ec2_factory, _run_state=run_state)
    except Exception as exc:
        _set_failure(
            table,
            _utc_now(),
            f"{type(exc).__name__}",
            config=config,
            calls_made=run_state.get("calls_made", 0),
            status="failed",
            extra={"collector_version": "1"},
        )
        raise
