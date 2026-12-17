"""Amazon WorkSpaces Applications fleets an operator allowlists: capacity reads and streaming URLs.

Amazon WorkSpaces Applications was called Amazon AppStream 2.0; its API
namespace is still ``appstream``. ``gco workspaces capacity`` and
``gco workspaces connect`` (``cli/commands/workspaces_cmd.py``) are the only
code that imports this module (ADR 0007). It manages no fleet: it creates,
starts, stops, resizes and deletes nothing. Its rows stay outside the Region
ranking (``recommend-region``, ``BACKENDS``) and the job queue.

* **Allowlist.** Only fleets the operator lists in a local JSON file
  (``--config`` or ``GCO_WORKSPACES_APPLICATIONS_CONFIG``) are read, each with
  its Region, fleet, stack, application and fleet type. Nothing is picked
  from the account, and a failed connect does not fall back to another fleet.
* **Truthful capacity.** Each row carries ``observed_at`` and ``valid_until``.
  A count the API did not return is ``null``, never 0; an access-denied or
  unreadable fleet is ``status: unknown``. No row is a reservation
  (``capacity_reserved`` is always ``false``) and the fleet types read
  differently: an ``ALWAYS_ON`` fleet's ``Available`` is the service-reported
  idle count, which can trail a newly started session and so overstate real
  idle capacity (about 47 seconds from session start in one live check), an
  ``ON_DEMAND`` fleet's ``Available`` is the service-reported count of capacity
  that starts on connect, not running compute at read time (desktop starts
  took about 1-3 minutes in two live checks), an ``ELASTIC`` fleet has no
  instance pool, and a multi-session fleet is counted in its session slots.
* **Streaming URLs.** ``connect`` requires the fleet ``RUNNING`` and the stack
  associated with it, derives the user ID from the caller's own STS identity
  (never from a flag), and asks for a short ``Validity``. The URL is returned
  to the caller to print on stdout only; it is never logged
  (``cli/log_redaction.py`` scrubs its shape from every log line), and an
  issued URL is not a capacity reservation.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from gco.aws_names import is_aws_region_name

#: Every row says where it came from.
SOURCE = "workspaces_applications"

#: The environment variable naming the allowlist file when ``--config`` is not given.
CONFIG_ENV = "GCO_WORKSPACES_APPLICATIONS_CONFIG"

ALWAYS_ON = "ALWAYS_ON"
ON_DEMAND = "ON_DEMAND"
ELASTIC = "ELASTIC"
FLEET_TYPES = (ALWAYS_ON, ON_DEMAND, ELASTIC)

#: ``session_fit`` values. None of them is a reservation.
FIT_AVAILABLE_NOW = "available_now"
FIT_START_ON_CONNECT = "start_on_connect"
FIT_NONE = "none"
FIT_UNKNOWN = "unknown"

DEFAULT_URL_VALIDITY_SECONDS = 60
#: A streaming URL opens a session for whoever holds it, so it lives briefly:
#: long enough to open it, never the API's 7-day maximum.
URL_VALIDITY_RANGE = (10, 300)
DEFAULT_CAPACITY_TTL_SECONDS = 60
CAPACITY_TTL_RANGE = (5, 900)
MAX_FLEETS = 50

#: ``CreateStreamingURL`` ``UserId``: 2-32 characters of ``[\w+=,.@-]``.
USER_ID_MAX = 32
_USER_ID = re.compile(r"^[\w+=,.@-]{2,32}$")
_USER_ID_CHAR = re.compile(r"[^\w+=,.@-]")
#: Fleet and stack names as the API accepts them.
_RESOURCE_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,100}$")
_APPLICATION = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
#: The caller ARN shapes a user ID can be derived from.
_ASSUMED_ROLE = re.compile(r"^arn:aws[a-z-]*:sts::\d{12}:assumed-role/[^/]+/(?P<name>[^/]+)$")
_IAM_USER = re.compile(r"^arn:aws[a-z-]*:iam::\d{12}:user/(?:[^/]+/)*(?P<name>[^/]+)$")

_TOP_KEYS = frozenset({"streaming_url_validity_seconds", "capacity_ttl_seconds", "fleets"})
_FLEET_KEYS = frozenset({"region", "fleet", "stack", "application", "application_id", "fleet_mode"})

#: Error codes that mean the caller may not read or act, as opposed to a fleet
#: that answered. They make a row unknown; they never read as zero capacity.
_DENIED_CODES = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "UnauthorizedOperation",
        "UnrecognizedClientException",
        "InvalidClientTokenId",
        "ExpiredToken",
        "ExpiredTokenException",
    }
)

#: Notes the fleet types carry on every row.
FLEET_TYPE_NOTES = {
    ALWAYS_ON: (
        "ALWAYS_ON: available_instances is the service-reported idle count at observed_at; "
        "it can trail a newly started session, so it can overstate real idle capacity "
        "(about 47 seconds from session start in one live check), and another user can take "
        "an instance before you connect"
    ),
    ON_DEMAND: (
        "ON_DEMAND: available_instances is the service-reported available count; capacity "
        "starts on connect and is not running compute at read time (desktop starts took "
        "about 1-3 minutes in two live checks), and the start can fail"
    ),
    ELASTIC: (
        "ELASTIC: no instance pool; the service draws from a shared pool when a user "
        "connects, so GCO cannot see capacity ahead of a session"
    ),
}
NO_CAPACITY_AT_ISSUE = (
    "the fleet showed no available instance or session slot when the URL was issued; "
    "the session will probably fail to start until capacity frees up"
)
NOT_RESERVED = "capacity is not reserved: a streaming URL does not hold an instance"


class WorkspacesApplicationsError(RuntimeError):
    """A configuration, read or connect failure, worded for the operator."""


# ---------------------------------------------------------------------------
# Allowlist
# ---------------------------------------------------------------------------


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise WorkspacesApplicationsError(message)


def _bounded_int(value: object, bounds: tuple[int, int], path: str) -> int:
    low, high = bounds
    if type(value) is not int or not low <= value <= high:
        raise WorkspacesApplicationsError(
            f"{path} must be an integer between {low} and {high}, got {value!r}"
        )
    return value


def _validate_fleet(raw: object, path: str) -> dict[str, Any]:
    _require(isinstance(raw, Mapping), f"{path} must be an object")
    assert isinstance(raw, Mapping)
    entry = {str(k): v for k, v in raw.items() if not str(k).startswith("_comment")}
    unknown = sorted(set(entry) - _FLEET_KEYS)
    _require(
        not unknown,
        f"{path} contains unknown key(s): {', '.join(unknown)}; "
        f"allowed keys: {', '.join(sorted(_FLEET_KEYS))}",
    )
    region = entry.get("region")
    _require(
        isinstance(region, str) and is_aws_region_name(region),
        f"{path}.region must be an AWS Region name, got {region!r}",
    )
    for key, pattern, what in (
        ("fleet", _RESOURCE_NAME, "a fleet name"),
        ("stack", _RESOURCE_NAME, "a stack name"),
        ("application", _APPLICATION, "a lowercase name of letters, digits and hyphens"),
    ):
        value = entry.get(key)
        _require(
            isinstance(value, str) and bool(pattern.fullmatch(value)),
            f"{path}.{key} must be {what}, got {value!r}",
        )
    application_id = entry.get("application_id")
    _require(
        application_id is None or (isinstance(application_id, str) and bool(application_id)),
        f"{path}.application_id must be a non-empty string when set, got {application_id!r}",
    )
    mode = entry.get("fleet_mode")
    _require(
        mode in FLEET_TYPES,
        f"{path}.fleet_mode must be one of {', '.join(FLEET_TYPES)}, got {mode!r}",
    )
    return {
        "region": region,
        "fleet": entry["fleet"],
        "stack": entry["stack"],
        "application": entry["application"],
        "application_id": application_id,
        "fleet_mode": mode,
    }


def validate_config(raw: object) -> dict[str, Any]:
    """Validate an allowlist document and return it with its defaults filled in.

    The document holds identifiers only; unknown keys are refused so no
    credential can be parked in it.
    """
    _require(isinstance(raw, Mapping), "the WorkSpaces Applications config must be a JSON object")
    assert isinstance(raw, Mapping)
    block = {str(k): v for k, v in raw.items() if not str(k).startswith("_comment")}
    unknown = sorted(set(block) - _TOP_KEYS)
    _require(
        not unknown,
        f"the config contains unknown key(s): {', '.join(unknown)}; "
        f"allowed keys: {', '.join(sorted(_TOP_KEYS))}",
    )
    validity = _bounded_int(
        block.get("streaming_url_validity_seconds", DEFAULT_URL_VALIDITY_SECONDS),
        URL_VALIDITY_RANGE,
        "streaming_url_validity_seconds",
    )
    ttl = _bounded_int(
        block.get("capacity_ttl_seconds", DEFAULT_CAPACITY_TTL_SECONDS),
        CAPACITY_TTL_RANGE,
        "capacity_ttl_seconds",
    )
    raw_fleets = block.get("fleets")
    _require(
        isinstance(raw_fleets, list) and 0 < len(raw_fleets) <= MAX_FLEETS,
        f"fleets must be a list of 1 to {MAX_FLEETS} fleets",
    )
    assert isinstance(raw_fleets, list)
    fleets = [_validate_fleet(item, f"fleets[{i}]") for i, item in enumerate(raw_fleets)]
    seen: set[tuple[str, str, str]] = set()
    for fleet in fleets:
        key = (fleet["region"], fleet["fleet"], fleet["stack"])
        _require(
            key not in seen,
            f"fleets lists fleet {key[1]} with stack {key[2]} in {key[0]} more than once",
        )
        seen.add(key)
    return {
        "streaming_url_validity_seconds": validity,
        "capacity_ttl_seconds": ttl,
        "fleets": fleets,
    }


def load_config(path: str | None, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Read and validate the allowlist from ``path``, else from :data:`CONFIG_ENV`.

    The integration is off until one of them names a file.
    """
    env = os.environ if environ is None else environ
    chosen = path or env.get(CONFIG_ENV, "").strip()
    _require(
        bool(chosen),
        "WorkSpaces Applications is not configured: pass --config FILE or set "
        f"{CONFIG_ENV} to a JSON allowlist of fleets (see docs/WORKSPACES_APPLICATIONS.md)",
    )
    try:
        document = json.loads(Path(chosen).read_text(encoding="utf-8"))
    except OSError as exc:
        raise WorkspacesApplicationsError(f"cannot read {chosen}: {exc.strerror}") from exc
    except ValueError as exc:
        raise WorkspacesApplicationsError(f"{chosen} is not valid JSON: {exc}") from exc
    return validate_config(document)


def select_fleets(
    config: Mapping[str, Any],
    *,
    region: str | None = None,
    fleet: str | None = None,
    stack: str | None = None,
    application: str | None = None,
) -> list[dict[str, Any]]:
    """The allowlisted fleets matching every filter given."""
    return [
        entry
        for entry in config["fleets"]
        if (region is None or entry["region"] == region)
        and (fleet is None or entry["fleet"] == fleet)
        and (stack is None or entry["stack"] == stack)
        and (application is None or entry["application"] == application)
    ]


# ---------------------------------------------------------------------------
# Capacity
# ---------------------------------------------------------------------------


def _iso(moment: datetime.datetime) -> str:
    return moment.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        code = response.get("Error", {}).get("Code")
        if isinstance(code, str) and code:
            return code
    return type(exc).__name__


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _list_associated_stacks(client: Any, fleet: str) -> list[str]:
    names: list[str] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"FleetName": fleet}
        if token:
            kwargs["NextToken"] = token
        page = client.list_associated_stacks(**kwargs)
        names.extend(str(name) for name in page.get("Names") or [])
        token = page.get("NextToken")
        if not token:
            return names


def _fit(row: Mapping[str, Any]) -> tuple[str, str | None]:
    """``session_fit`` for a row read without error, with the reason when it is not a count."""
    if row["observed_mode"] != row["fleet_mode"]:
        return FIT_UNKNOWN, (
            f"the fleet reports type {row['observed_mode']}, the allowlist says {row['fleet_mode']}"
        )
    if row["stack_associated"] is not True:
        return FIT_NONE, f"stack {row['stack']} is not associated with fleet {row['fleet']}"
    if row["state"] != "RUNNING":
        return FIT_NONE, f"the fleet is {row['state']}, not RUNNING"
    if row["fleet_mode"] == ELASTIC:
        return FIT_UNKNOWN, None
    available = row["available_sessions"]
    if available is None:
        return FIT_UNKNOWN, "the fleet reported no available count"
    if available == 0:
        return FIT_NONE, None
    return (FIT_AVAILABLE_NOW if row["fleet_mode"] == ALWAYS_ON else FIT_START_ON_CONNECT), None


def read_fleet(
    client: Any, entry: Mapping[str, Any], *, now: datetime.datetime, ttl_seconds: int
) -> dict[str, Any]:
    """One allowlisted fleet as a capacity row: ``DescribeFleets`` plus ``ListAssociatedStacks``.

    A read that fails leaves every count it would have filled ``null`` and the
    row ``status: unknown`` with the error code; counts already read stay.
    """
    row: dict[str, Any] = {
        "source": SOURCE,
        "region": entry["region"],
        "fleet": entry["fleet"],
        "stack": entry["stack"],
        "application": entry["application"],
        "fleet_mode": entry["fleet_mode"],
        "observed_mode": None,
        "state": None,
        "instance_type": None,
        "platform": None,
        "max_sessions_per_instance": None,
        "max_concurrent_sessions": None,
        "instances": {"desired": None, "running": None, "in_use": None, "available": None},
        "user_sessions": {"desired": None, "actual": None, "active": None, "available": None},
        "available_sessions": None,
        "available_sessions_unit": None,
        "stack_associated": None,
        "fleet_errors": [],
        "capacity_reserved": False,
        "status": "ok",
        "error": None,
        "session_fit": FIT_UNKNOWN,
        "observed_at": _iso(now),
        "valid_until": _iso(now + datetime.timedelta(seconds=ttl_seconds)),
        "notes": [FLEET_TYPE_NOTES[entry["fleet_mode"]]],
    }
    try:
        fleets = client.describe_fleets(Names=[entry["fleet"]]).get("Fleets") or []
    except Exception as exc:
        return _unknown(row, exc, "DescribeFleets")
    if not fleets:
        row.update(status="unknown", error="FleetNotFound")
        row["notes"].append("DescribeFleets returned no fleet by that name")
        return row
    fleet = fleets[0]
    status = fleet.get("ComputeCapacityStatus") or {}
    per_instance = _count(fleet.get("MaxSessionsPerInstance"))
    row.update(
        observed_mode=fleet.get("FleetType"),
        state=fleet.get("State"),
        instance_type=fleet.get("InstanceType"),
        platform=fleet.get("Platform"),
        max_sessions_per_instance=per_instance,
        max_concurrent_sessions=_count(fleet.get("MaxConcurrentSessions")),
        fleet_errors=sorted(
            {str(e.get("ErrorCode")) for e in fleet.get("FleetErrors") or [] if e.get("ErrorCode")}
        ),
    )
    row["instances"] = {
        "desired": _count(status.get("Desired")),
        "running": _count(status.get("Running")),
        "in_use": _count(status.get("InUse")),
        "available": _count(status.get("Available")),
    }
    row["user_sessions"] = {
        "desired": _count(status.get("DesiredUserSessions")),
        "actual": _count(status.get("ActualUserSessions")),
        "active": _count(status.get("ActiveUserSessions")),
        "available": _count(status.get("AvailableUserSessions")),
    }
    if entry["fleet_mode"] == ELASTIC:
        row["available_sessions_unit"] = None
    elif per_instance is not None and per_instance > 1:
        row["available_sessions"] = row["user_sessions"]["available"]
        row["available_sessions_unit"] = "session_slots"
        row["notes"].append(
            f"multi-session fleet ({per_instance} sessions per instance): counted in session slots"
        )
    else:
        row["available_sessions"] = row["instances"]["available"]
        row["available_sessions_unit"] = "instances"
    if row["fleet_errors"]:
        row["notes"].append("the fleet reports errors: " + ", ".join(row["fleet_errors"]))
    try:
        row["stack_associated"] = entry["stack"] in _list_associated_stacks(client, entry["fleet"])
    except Exception as exc:
        return _unknown(row, exc, "ListAssociatedStacks")
    fit, reason = _fit(row)
    row["session_fit"] = fit
    if fit == FIT_UNKNOWN and reason:
        row["status"] = "unknown"
    if reason:
        row["notes"].append(reason)
    return row


def _unknown(row: dict[str, Any], exc: Exception, call: str) -> dict[str, Any]:
    code = _error_code(exc)
    row.update(status="unknown", error=code, session_fit=FIT_UNKNOWN)
    if code in _DENIED_CODES:
        row["notes"].append(f"{call} was denied ({code}): capacity unknown, not zero")
    else:
        row["notes"].append(f"{call} failed ({code}): capacity unknown, not zero")
    return row


def current_fit(row: Mapping[str, Any], now: datetime.datetime) -> str:
    """``session_fit`` as of ``now``: a row past its ``valid_until`` is unknown."""
    valid_until = datetime.datetime.fromisoformat(str(row["valid_until"]).replace("Z", "+00:00"))
    return FIT_UNKNOWN if now >= valid_until else str(row["session_fit"])


ClientFactory = Callable[[str, str], Any]
"""``(service, region) -> client``; ``boto3.client`` in the CLI, a fake in tests."""


def read_capacity(
    config: Mapping[str, Any],
    entries: Sequence[Mapping[str, Any]],
    client_factory: ClientFactory,
    *,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Read every entry, one client per Region; a client that cannot be built is an unknown row."""
    moment = now or datetime.datetime.now(datetime.UTC)
    ttl = int(config["capacity_ttl_seconds"])
    clients: dict[str, Any] = {}
    rows = []
    for entry in entries:
        region = str(entry["region"])
        try:
            client = clients.get(region) or client_factory("appstream", region)
        except Exception as exc:
            rows.append(_unknown(_blank_row(entry, moment, ttl), exc, "the appstream client"))
            continue
        clients[region] = client
        rows.append(read_fleet(client, entry, now=moment, ttl_seconds=ttl))
    return {
        "source": SOURCE,
        "observed_at": _iso(moment),
        "valid_until": _iso(moment + datetime.timedelta(seconds=ttl)),
        "capacity_reserved": False,
        "fleets": rows,
    }


def _blank_row(entry: Mapping[str, Any], now: datetime.datetime, ttl: int) -> dict[str, Any]:
    return {
        "source": SOURCE,
        "region": entry["region"],
        "fleet": entry["fleet"],
        "stack": entry["stack"],
        "application": entry["application"],
        "fleet_mode": entry["fleet_mode"],
        "capacity_reserved": False,
        "status": "unknown",
        "error": None,
        "session_fit": FIT_UNKNOWN,
        "observed_at": _iso(now),
        "valid_until": _iso(now + datetime.timedelta(seconds=ttl)),
        "notes": [FLEET_TYPE_NOTES[entry["fleet_mode"]]],
    }


def _cell(value: object) -> str:
    return "-" if value is None else str(value)


def render_table(report: Mapping[str, Any], now: datetime.datetime | None = None) -> str:
    """The report as the terminal shows it; fit is re-evaluated against ``now`` for staleness."""
    moment = now or datetime.datetime.now(datetime.UTC)
    header = ("REGION", "FLEET", "STACK", "APP", "TYPE", "STATE", "INSTANCE", "AVAILABLE", "FIT")
    table = [header]
    notes: list[str] = []
    for row in report["fleets"]:
        available = row.get("available_sessions")
        unit = row.get("available_sessions_unit")
        shown = _cell(available) + (
            " slots" if unit == "session_slots" and available is not None else ""
        )
        table.append(
            (
                row["region"],
                row["fleet"],
                row["stack"],
                row["application"],
                row["fleet_mode"],
                _cell(row.get("state")),
                _cell(row.get("instance_type")),
                shown,
                current_fit(row, moment),
            )
        )
        notes.extend(f"{row['fleet']}: {note}" for note in row["notes"])
    widths = [max(len(str(line[i])) for line in table) for i in range(len(header))]
    lines = [
        "  ".join(str(v).ljust(w) for v, w in zip(line, widths, strict=True)).rstrip()
        for line in table
    ]
    return "\n".join(
        [
            "WorkSpaces Applications capacity (read-only; nothing is reserved)",
            f"  Observed {report['observed_at']}, valid until {report['valid_until']}",
            *("  " + line for line in lines),
            *("  - " + note for note in notes),
        ]
    )


# ---------------------------------------------------------------------------
# Streaming URLs
# ---------------------------------------------------------------------------


def user_id_for_caller(caller_arn: str) -> str:
    """The WorkSpaces Applications user ID for an STS identity.

    The assumed-role session name, or the IAM user name, is used as it is when
    it already fits ``UserId`` (2-32 characters of ``[\\w+=,.@-]``). Otherwise
    disallowed characters become ``_`` and the result is cut to 23 characters
    plus ``-`` and 8 hex digits of the name's SHA-256, so two names never fold
    into one ID by sanitizing or cutting. The ID decides whose session and
    persistent storage a URL opens, so it is never taken from a flag.
    """
    match = _ASSUMED_ROLE.fullmatch(caller_arn) or _IAM_USER.fullmatch(caller_arn)
    _require(
        match is not None,
        "the caller must be an IAM user or an assumed-role session to derive a WorkSpaces "
        f"Applications user ID (got {caller_arn.split(':')[-1].split('/')[0] or 'an unknown principal'})",
    )
    assert match is not None
    name = match.group("name")
    if _USER_ID.fullmatch(name):
        return name
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    return f"{_USER_ID_CHAR.sub('_', name)[: USER_ID_MAX - 9]}-{digest}"


def connect(
    config: Mapping[str, Any],
    entry: Mapping[str, Any],
    client_factory: ClientFactory,
    *,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Issue a streaming URL on one allowlisted fleet for the caller's own user ID.

    Refuses a fleet that is not ``RUNNING``, whose type differs from the
    allowlist, or whose stack is not associated with it. An API refusal
    (``ResourceNotAvailableException``, an insufficient-capacity error, a
    denial) is reported with its code; no other fleet is tried. The result
    holds the URL for the caller to print on stdout; nothing here logs it.
    """
    moment = now or datetime.datetime.now(datetime.UTC)
    region = str(entry["region"])
    try:
        client = client_factory("appstream", region)
        caller = str(client_factory("sts", region).get_caller_identity()["Arn"])
    except Exception as exc:
        raise WorkspacesApplicationsError(
            f"cannot reach WorkSpaces Applications or STS in {region} ({_error_code(exc)})"
        ) from exc
    user_id = user_id_for_caller(caller)
    row = read_fleet(client, entry, now=moment, ttl_seconds=int(config["capacity_ttl_seconds"]))
    if row["status"] != "ok" and row["error"]:
        raise WorkspacesApplicationsError(
            f"cannot confirm fleet {entry['fleet']} is usable: {row['notes'][-1]}"
        )
    if row["observed_mode"] != entry["fleet_mode"]:
        raise WorkspacesApplicationsError(row["notes"][-1])
    if row["stack_associated"] is not True or row["state"] != "RUNNING":
        raise WorkspacesApplicationsError(f"refusing to connect: {row['notes'][-1]}")
    existing = _existing_session(client, entry, user_id)
    request: dict[str, Any] = {
        "StackName": entry["stack"],
        "FleetName": entry["fleet"],
        "UserId": user_id,
        "Validity": int(config["streaming_url_validity_seconds"]),
    }
    if entry.get("application_id"):
        request["ApplicationId"] = entry["application_id"]
    try:
        answer = client.create_streaming_url(**request)
    except Exception as exc:
        code = _error_code(exc)
        hint = (
            " The fleet had no capacity for the session; GCO does not try another fleet."
            if code == "ResourceNotAvailableException" or "InsufficientCapacity" in code
            else ""
        )
        raise WorkspacesApplicationsError(
            f"CreateStreamingURL on {entry['fleet']}/{entry['stack']} failed ({code}).{hint}"
        ) from None
    expires = answer.get("Expires")
    notes = [
        "URL issued; capacity not reserved. The session starts when the URL is opened and "
        "can still fail then; the capacity read beforehand guarantees nothing.",
        FLEET_TYPE_NOTES[entry["fleet_mode"]],
    ]
    if existing is True:
        notes.append("this user already has a session on the fleet; the URL reconnects to it")
    return {
        "source": SOURCE,
        "region": region,
        "fleet": entry["fleet"],
        "stack": entry["stack"],
        "application": entry["application"],
        "fleet_mode": entry["fleet_mode"],
        "user_id": user_id,
        "streaming_url": answer["StreamingURL"],
        "expires_at": _iso(expires) if isinstance(expires, datetime.datetime) else None,
        "validity_seconds": request["Validity"],
        "session_fit_at_issue": row["session_fit"],
        "existing_session": existing,
        "capacity_reserved": False,
        "notes": notes,
    }


def _existing_session(client: Any, entry: Mapping[str, Any], user_id: str) -> bool | None:
    """Whether the user already streams from this fleet and stack; ``None`` when it cannot be read.

    The service reconnects a user to an active session, so a second connect
    does not start a second session.
    """
    try:
        page = client.describe_sessions(
            StackName=entry["stack"],
            FleetName=entry["fleet"],
            UserId=user_id,
            AuthenticationType="API",
        )
    except Exception:
        return None
    return bool(page.get("Sessions"))


def render_connect(result: Mapping[str, Any]) -> str:
    """The connect result for stdout: the URL on its own line, then what it does and does not mean."""
    return "\n".join(
        [
            "URL issued; capacity not reserved.",
            f"  Fleet {result['fleet']} ({result['fleet_mode']}), stack {result['stack']}, "
            f"{result['region']}, user {result['user_id']}",
            f"  Expires {result['expires_at'] or 'in ' + str(result['validity_seconds']) + ' seconds'}"
            " (open it before then; it is a bearer link: do not share or paste it)",
            str(result["streaming_url"]),
            *(
                ["  - " + NO_CAPACITY_AT_ISSUE]
                if result.get("session_fit_at_issue") == FIT_NONE
                and result.get("existing_session") is not True
                else []
            ),
            *("  - " + note for note in result["notes"][1:]),
        ]
    )
