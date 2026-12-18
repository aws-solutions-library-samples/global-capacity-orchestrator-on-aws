"""Display-only EC2 Capacity Manager supportability plans and read model.

The collector Lambda (``lambda/capacity-supportability``) writes successful
observations and versioned complete-snapshot candidates into the existing
``{project}-capacity-history`` table.  This module is the read side.  It never
calls Capacity Manager and it never turns a band into a number.

Storage invariants:

* every new item uses an underscore-prefixed partition namespace and has no
  top-level ``instance_type`` attribute, so the existing ``by-timestamp`` GSI
  and history readers do not see it;
* the scored type is ``scored_instance_type``;
* status/data reads use ``Query`` only, which is also what the MCP role grants;
* exact amount lookup only: no next-above, lower-amount, or interpolation;
* failed collection never changes the complete-snapshot pointer.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

SUPPORTED_MARKET = "on-demand"
SUPPORTED_UNIT = "instances"
DEFAULT_AMOUNTS: tuple[int, ...] = (1, 4)
DEFAULT_POLL_INTERVAL_MINUTES = 60
DEFAULT_MAX_CALLS_PER_HOUR = 40
DEFAULT_RETENTION_DAYS = 7
KNOWN_SCORES = frozenset({"high", "medium", "low", "unsupported"})

STATUS_PK = "_supportability-status"
LEDGER_PK = "_supportability-ledger"
LOCK_PK = "_supportability-lock"
SNAPSHOT_PREFIX = "_supportability"
OBSERVATION_PREFIX = "_supportability-obs"

ADVISORY_NOTE = (
    "Point-in-time EC2 Capacity Manager supportability for the exact instance "
    "type, Availability Zone ID, market, unit, and amount. It is not a "
    "reservation or a launch guarantee."
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def snapshot_pk(market: str, instance_type: str, region: str) -> str:
    """Partition key for versioned complete-snapshot candidates."""
    return f"{SNAPSHOT_PREFIX}#{market}#{instance_type}#{region}"


def observation_pk(market: str, instance_type: str, region: str) -> str:
    """Partition key for successful observation history."""
    return f"{OBSERVATION_PREFIX}#{market}#{instance_type}#{region}"


def snapshot_sk(snapshot_id: str, amount: int) -> str:
    """Sort key for one type/Region/amount candidate in a complete snapshot."""
    return f"snap#{snapshot_id}#{amount:06d}"


def observation_sk(observed_at: str, amount: int) -> str:
    """Sort key for one successful observation."""
    return f"at#{observed_at}#{amount:06d}"


def canonical_request(request: Mapping[str, Any]) -> str:
    """Compact canonical JSON for a score request."""
    return json.dumps(request, sort_keys=True, separators=(",", ":"))


def config_id_for(request: Mapping[str, Any]) -> str:
    """Request-shape provenance only; never a score identity or dedup key."""
    return hashlib.sha256(canonical_request(request).encode()).hexdigest()[:12]


def score_state(value: Any) -> dict[str, Any]:
    """Map a service score to the explicit A8 state object."""
    if value in KNOWN_SCORES:
        return {"state": "observed", "score": value}
    return {"state": "unknown_service_value", "raw_service_value": value}


@dataclass(frozen=True)
class PlannedRequest:
    """One stable, canonical Capacity Manager scoring request."""

    request: dict[str, Any]
    region: str
    amount: int
    az_ids: tuple[str, ...]
    instance_types: tuple[str, ...]

    @property
    def config_id(self) -> str:
        return config_id_for(self.request)


@dataclass(frozen=True)
class SupportabilityPlan:
    """Complete unpruned request plan for a collection run."""

    requests: tuple[PlannedRequest, ...]
    plan_digest: str

    @property
    def planned_calls(self) -> int:
        """One attributes call plus every scoring call."""
        return len(self.requests) + 1


def build_supportability_plan(
    *,
    instance_types: Sequence[str],
    az_ids_by_region: Mapping[str, Sequence[str]],
    amounts: Sequence[int],
    market: str = SUPPORTED_MARKET,
) -> SupportabilityPlan:
    """Build the stable sorted plan.

    AZ IDs are chunked in groups of at most ten. For an AZ chunk of size A,
    type chunks hold ``min(50, floor(100/A))`` types, so a request never
    exceeds the service's 10-AZ, 50-type, or 100-combination limits. Every
    requested pair appears exactly once per amount. A Region with more than
    ten selected standard AZs fails rather than overwriting a second chunk.
    """
    types = tuple(sorted(set(instance_types)))
    amounts_sorted = tuple(sorted(set(amounts)))
    planned: list[PlannedRequest] = []

    for amount in amounts_sorted:
        for region in sorted(az_ids_by_region):
            az_ids = tuple(sorted(set(az_ids_by_region[region])))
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
                    request = {
                        "MarketType": market,
                        "CapacityAmount": amount,
                        "CapacityUnit": SUPPORTED_UNIT,
                        "CapacityAvailabilityZoneIds": list(az_chunk),
                        "InstanceTypes": list(type_chunk),
                    }
                    planned.append(
                        PlannedRequest(
                            request=request,
                            region=region,
                            amount=amount,
                            az_ids=az_chunk,
                            instance_types=type_chunk,
                        )
                    )

    digest = hashlib.sha256(
        "\n".join(canonical_request(item.request) for item in planned).encode()
    ).hexdigest()
    return SupportabilityPlan(requests=tuple(planned), plan_digest=digest)


def _resolve_table_name() -> str:
    try:
        from cli.config import get_config

        project = get_config().project_name
        if project:
            return f"{project}-capacity-history"
    except Exception:
        pass
    return os.getenv("CAPACITY_HISTORY_TABLE_NAME", "gco-capacity-history")


def _resolve_region() -> str:
    try:
        from cli.config import get_config

        return get_config().global_region or "us-east-1"
    except Exception:
        return os.getenv("DYNAMODB_REGION") or os.getenv("REGION") or "us-east-1"


class CapacitySupportabilityStore:
    """Query-only reader for the supportability item families."""

    def __init__(
        self,
        table_name: str | None = None,
        region: str | None = None,
        *,
        now: datetime | None = None,
    ) -> None:
        self.table_name = (
            table_name or os.getenv("CAPACITY_HISTORY_TABLE_NAME") or _resolve_table_name()
        )
        self._region = (
            region or os.getenv("DYNAMODB_REGION") or os.getenv("REGION") or _resolve_region()
        )
        self._now = now
        self._table = boto3.resource("dynamodb", region_name=self._region).Table(self.table_name)

    def _query(self, **kwargs: Any) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            response = self._table.query(**kwargs)
            items.extend(response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                return items
            kwargs["ExclusiveStartKey"] = last_key

    def get_status(self) -> dict[str, Any] | None:
        """Read the collector status/complete-pointer item with Query."""
        items = self._query(KeyConditionExpression=Key("pk").eq(STATUS_PK) & Key("sk").eq("latest"))
        return items[0] if items else None

    def get_snapshot(
        self,
        instance_type: str,
        region: str,
        amount: int,
        *,
        market: str = SUPPORTED_MARKET,
        snapshot_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Read one exact-amount candidate from a complete snapshot."""
        pointer = snapshot_id or (self.get_status() or {}).get("latest_complete_snapshot_id")
        if not pointer:
            return None
        items = self._query(
            KeyConditionExpression=(
                Key("pk").eq(snapshot_pk(market, instance_type, region))
                & Key("sk").eq(snapshot_sk(str(pointer), amount))
            )
        )
        return items[0] if items else None

    def get_snapshot_amounts(
        self,
        instance_type: str,
        region: str,
        *,
        market: str = SUPPORTED_MARKET,
        snapshot_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Read all amounts for one type/Region in the complete snapshot."""
        pointer = snapshot_id or (self.get_status() or {}).get("latest_complete_snapshot_id")
        if not pointer:
            return []
        return self._query(
            KeyConditionExpression=(
                Key("pk").eq(snapshot_pk(market, instance_type, region))
                & Key("sk").begins_with(f"snap#{pointer}#")
            )
        )

    def get_observations(
        self,
        instance_type: str,
        region: str,
        *,
        market: str = SUPPORTED_MARKET,
        hours_back: int = 168,
    ) -> list[dict[str, Any]]:
        """Read successful observations for explicit history output."""
        cutoff = (_utc_now() - timedelta(hours=hours_back)).isoformat()
        return self._query(
            KeyConditionExpression=(
                Key("pk").eq(observation_pk(market, instance_type, region))
                & Key("sk").gte(f"at#{cutoff}")
            ),
            ScanIndexForward=True,
        )

    def history_summary(
        self,
        instance_type: str,
        region: str,
        *,
        market: str = SUPPORTED_MARKET,
        hours_back: int = 168,
    ) -> dict[str, Any]:
        """Count observations and score transitions; never assert repeatability."""
        observations = self.get_observations(
            instance_type, region, market=market, hours_back=hours_back
        )
        counts: Counter[str] = Counter()
        transitions: list[dict[str, Any]] = []
        previous: dict[tuple[str, int], str] = {}
        for item in observations:
            states = item.get("scores", {})
            amount = int(item.get("amount", 0))
            for az_id, state in states.items():
                value = (
                    state.get("score") if state.get("state") == "observed" else state.get("state")
                )
                counts[str(value)] += 1
                key = (az_id, amount)
                if key in previous and previous[key] != value:
                    transitions.append(
                        {
                            "az_id": az_id,
                            "amount": amount,
                            "from": previous[key],
                            "to": value,
                            "observed_at": item.get("observed_at"),
                        }
                    )
                previous[key] = str(value)
        return {
            "instance_type": instance_type,
            "region": region,
            "market": market,
            "hours_back": hours_back,
            "observation_count": len(observations),
            "counts_by_state": dict(sorted(counts.items())),
            "transitions": transitions,
        }

    def current_document(
        self,
        instance_type: str,
        region: str,
        amount: int,
        *,
        market: str = SUPPORTED_MARKET,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Build the stable A9 document for one exact-amount query."""
        now = now or self._now or _utc_now()
        status = self.get_status()
        collector = {
            "status": (status or {}).get("status", "not_collected"),
            "reason": (status or {}).get("reason"),
            "last_attempt_at": (status or {}).get("last_attempt_at"),
            "last_success_at": (status or {}).get("last_success_at"),
            "home_region": (status or {}).get("home_region"),
            "organizations_access": (status or {}).get("organizations_access"),
            "botocore_version": (status or {}).get("botocore_version"),
        }
        document: dict[str, Any] = {
            "enabled": True,
            "market": market,
            "unit": SUPPORTED_UNIT,
            "amount": amount,
            "instance_type": instance_type,
            "region": region,
            "collector": collector,
            "snapshot_id": (status or {}).get("latest_complete_snapshot_id"),
            "scores": {},
            "coverage": {
                "eligible_az_ids": [],
                "observed_az_ids": [],
                "fresh_az_ids": [],
                "best_observed_az": None,
                "best_observed_score": None,
                "counts_by_state": {},
                "complete_snapshot_at": (status or {}).get("latest_complete_at"),
            },
            "note": ADVISORY_NOTE,
        }
        pointer = (status or {}).get("latest_complete_snapshot_id")
        if not pointer:
            document["state"] = "not_collected"
            return document

        snapshot = self.get_snapshot(
            instance_type, region, amount, market=market, snapshot_id=str(pointer)
        )
        if snapshot is None:
            document["state"] = "amount_not_collected"
            document["configured_amounts"] = (status or {}).get("amounts", [])
            document["remediation"] = (
                "Query a collected amount or add the exact amount to "
                "historical.supportability.amounts; no nearest-amount answer is made."
            )
            return document

        states = dict(snapshot.get("scores", {}))
        valid_until = _parse_iso(str(snapshot.get("valid_until", "")))
        stale = valid_until is None or now > valid_until
        observed_az_ids = sorted(
            az_id
            for az_id, state in states.items()
            if state.get("state") in {"observed", "unknown_service_value"}
        )
        fresh_az_ids = [] if stale else observed_az_ids
        counts = Counter(
            state.get("score") if state.get("state") == "observed" else state.get("state")
            for state in states.values()
        )
        best_az, best_score = _best_observed(states)
        document.update(
            {
                "snapshot_id": snapshot.get("snapshot_id", pointer),
                "scores": states,
                "observed_at": snapshot.get("observed_at"),
                "valid_until": snapshot.get("valid_until"),
                "stale": stale,
                "state": "stale" if stale else "observed",
                "coverage": {
                    "eligible_az_ids": sorted(states),
                    "observed_az_ids": observed_az_ids,
                    "fresh_az_ids": fresh_az_ids,
                    "best_observed_az": best_az,
                    "best_observed_score": best_score,
                    "counts_by_state": dict(sorted(counts.items())),
                    "complete_snapshot_at": (status or {}).get("latest_complete_at"),
                },
            }
        )
        return document


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError, AttributeError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _best_observed(states: Mapping[str, Mapping[str, Any]]) -> tuple[str | None, str | None]:
    """Return one best observed AZ for display, never a Region capacity promise."""
    rank = {"low": 1, "medium": 2, "high": 3}
    best_az: str | None = None
    best_score: str | None = None
    for az_id in sorted(states):
        state = states[az_id]
        score = state.get("score")
        if state.get("state") != "observed" or score not in rank:
            continue
        if best_score is None or rank[str(score)] > rank[best_score]:
            best_az, best_score = az_id, str(score)
    return best_az, best_score


def get_capacity_supportability_store(
    table_name: str | None = None,
    region: str | None = None,
) -> CapacitySupportabilityStore:
    """Factory for the read-only supportability store."""
    return CapacitySupportabilityStore(table_name=table_name, region=region)
