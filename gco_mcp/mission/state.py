"""Persistence backends for the Mission goal-directed iteration loop.

This module defines the :class:`MissionStateBackend` protocol — the narrow
interface the engine and tool wrappers depend on for loading, saving,
listing, and deleting :class:`~mcp.mission.types.SessionState` records.
Concrete implementations (filesystem, DynamoDB) and the
:func:`get_backend` resolver land in follow-on slices of this file. The
protocol is declared with :func:`typing.runtime_checkable` so tests can
assert backend conformance with ``isinstance`` rather than relying on
duck-typed call sites.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import tempfile
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

from . import SCHEMA_VERSION, deployment
from .types import TERMINAL_STATES, SessionState

logger = logging.getLogger(__name__)


@runtime_checkable
class MissionStateBackend(Protocol):
    """Storage contract for Mission session records.

    All four methods operate on whole :class:`SessionState` payloads keyed
    by ``session_id``. Implementations are responsible for whatever
    serialization, atomicity, and access-control guarantees their backing
    store provides; callers treat the interface as opaque key-value
    storage with a list operation that returns lightweight metadata
    rather than full session bodies.
    """

    def load_session(self, session_id: str) -> SessionState | None:
        """Return the session record for ``session_id`` or ``None`` if absent.

        Implementations return ``None`` for both unknown ``session_id`` and
        records whose ``version`` does not match the current
        :data:`mcp.mission.SCHEMA_VERSION`; the caller cannot distinguish
        the two and treats both as a missing session.
        """
        ...

    def save_session(self, session: SessionState) -> None:
        """Persist ``session`` keyed by its ``session_id`` field.

        Writes are expected to be atomic from the reader's perspective: a
        concurrent :meth:`load_session` either sees the prior record or
        the new one, never a partial write.
        """
        ...

    def list_sessions(self, filter: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return lightweight metadata for sessions matching ``filter``.

        Each returned dict carries identifying fields (``session_id``,
        ``status``, ``created_at``, and similar) rather than the full
        :class:`SessionState`. ``filter`` is an implementation-defined
        mapping; passing ``None`` lists every session the backend can
        see.
        """
        ...

    def delete_session(self, session_id: str) -> bool:
        """Remove ``session_id`` and return ``True`` if a record was deleted.

        Returns ``False`` when no record existed; implementations do not
        raise on a missing key so that callers can use ``delete_session``
        as an idempotent cleanup primitive.
        """
        ...


class FilesystemBackend:
    """JSON-on-disk implementation of :class:`MissionStateBackend`.

    Each session is persisted as ``<root>/<session_id>.json`` with its
    matching :class:`~mcp.mission.types.SessionState` payload; the
    Final_Report (when present) lives alongside it as
    ``<root>/<session_id>.report.json``. Writes go through the standard
    "temp file in the same directory, ``fsync``, then ``os.replace``"
    pattern so a reader concurrent with a writer always sees either the
    prior version of the file or the new one — never a partial JSON
    document. The temp file lives in the same directory as the final
    target so ``os.replace`` is a same-filesystem rename and therefore
    atomic on POSIX.

    On POSIX systems the root directory is created (and re-asserted) at
    mode ``0o700`` and every session and report file is written at mode
    ``0o600`` so persisted state is unreadable to other local users.
    Permission calls are gated on ``os.name != "nt"`` because the POSIX
    permission model does not apply on Windows; the backend still works
    on Windows, just without the explicit mode tightening.
    """

    def __init__(self, root: Path | None = None) -> None:
        self.root = root if root is not None else Path.home() / ".gco" / "missions"
        self._root_initialized = False

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #

    def _ensure_root(self) -> None:
        """Create the root directory on first use, idempotently.

        We defer the ``mkdir`` to the first write so simply constructing
        a backend (e.g. in the resolver in :func:`get_backend`) does not
        eagerly create ``~/.gco/missions`` on a host that ends up using
        a different backend.
        """
        if self._root_initialized:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                # Best-effort tightening: a directory we already own with
                # different permissions is still safer to use than to
                # refuse the write outright. 0o700 (owner-only) is
                # intentional for ~/.gco/missions: session JSON contains
                # operator-supplied directives, criteria, observations,
                # and tool-call results that should not be readable by
                # other local users.
                # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
                os.chmod(self.root, 0o700)
        self._root_initialized = True

    def _session_path(self, session_id: str) -> Path:
        return self.root / f"{session_id}.json"

    def _report_path(self, session_id: str) -> Path:
        return self.root / f"{session_id}.report.json"

    # ------------------------------------------------------------------ #
    # protocol methods
    # ------------------------------------------------------------------ #

    def load_session(self, session_id: str) -> SessionState | None:
        """Return the persisted session or ``None`` for missing/unsupported.

        Returns ``None`` when the file does not exist, when the root
        directory has not been created yet, when the JSON cannot be
        parsed, or when the on-disk ``version`` field does not match
        :data:`mcp.mission.SCHEMA_VERSION`. Version mismatches log a
        single warning naming the unsupported value so an operator can
        spot stale state without having to grep the directory by hand.
        """
        path = self._session_path(session_id)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            return None

        try:
            payload = json.loads(text)
        except ValueError:
            return None

        if not isinstance(payload, dict):
            return None

        version = payload.get("version")
        if version != SCHEMA_VERSION:
            logger.warning(
                "Refusing to load Mission session %s: unsupported schema version %r",
                session_id,
                version,
            )
            return None

        return payload  # type: ignore[return-value]

    def save_session(self, session: SessionState) -> None:
        """Persist ``session`` atomically to ``<root>/<session_id>.json``.

        Opens a temp file in the same directory, dumps JSON, flushes and
        ``fsync``s, applies POSIX mode ``0o600`` (when supported), then
        ``os.replace``s onto the final path. A failure mid-write leaves
        the temp file behind but never replaces the existing final file,
        so the previously-persisted state remains loadable.

        Defense-in-depth strip. The validators in
        :mod:`mcp.mission.validation` attach a cached
        :class:`ast.Expression` under ``_parsed_ast`` on every
        ``predicate`` criterion. That object is not JSON-serialisable;
        a caller that hands a freshly-validated session straight to
        ``save_session`` without first stripping the cache would
        raise :class:`TypeError` at ``json.dump`` time. We strip
        unconditionally here so every persistence path stays correct
        regardless of which caller forgot. The strip is cheap and
        idempotent on already-clean inputs.
        """
        # Local import: ``mission.validation`` is part of the same
        # package so this isn't a cross-package edge, just a
        # dependency-direction kept lazy to keep the eager import
        # surface of ``state`` minimal.
        from .validation import strip_private_fields

        self._ensure_root()
        session_id = session["session_id"]
        final = self._session_path(session_id)
        cleaned = cast("SessionState", strip_private_fields(session))

        try:
            tmp = tempfile.NamedTemporaryFile(  # noqa: SIM115 - explicit close+replace below
                mode="w",
                encoding="utf-8",
                dir=str(self.root),
                prefix=f"{session_id}.",
                suffix=".json.tmp",
                delete=False,
            )
            try:
                json.dump(cleaned, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            finally:
                tmp.close()

            if os.name != "nt":
                with contextlib.suppress(OSError):
                    # Same rationale as in ``_ensure_root`` — proceed
                    # with the replace rather than abandoning a write
                    # we already fsynced.
                    os.chmod(tmp.name, 0o600)

            os.replace(tmp.name, final)
        except OSError as exc:
            # Re-raise with the underlying message intact so callers and
            # operators see the real cause (disk full, permission denied,
            # etc.) rather than a wrapped abstraction.
            raise OSError(str(exc)) from exc

    def list_sessions(self, filter: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return summary dicts for every parseable session under ``root``.

        Each entry has the shape ``{"session_id", "status", "created_at",
        "iteration_count"}``. Sessions whose JSON fails to parse, whose
        version is unsupported, or which are missing required summary
        fields are silently skipped (one debug-log line per skip) so a
        single corrupt file cannot block listing the rest.

        ``filter`` currently supports the ``status`` key only; callers
        pass ``{"status": "running"}`` to narrow the list.
        """
        if not self.root.exists():
            return []

        results: list[dict[str, Any]] = []
        for path in self.root.glob("*.json"):
            # Skip the sibling report files — they share the directory
            # but are not session payloads.
            if path.name.endswith(".report.json"):
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except OSError, ValueError:
                logger.debug("Skipping unreadable Mission file: %s", path)
                continue
            if not isinstance(payload, dict):
                logger.debug("Skipping non-object Mission file: %s", path)
                continue
            if payload.get("version") != SCHEMA_VERSION:
                logger.debug(
                    "Skipping Mission file %s with unknown version %r",
                    path,
                    payload.get("version"),
                )
                continue

            summary = {
                "session_id": payload.get("session_id", path.stem),
                "status": payload.get("status"),
                "created_at": payload.get("created_at"),
                "iteration_count": len(payload.get("iterations", []) or []),
            }
            results.append(summary)

        if filter and "status" in filter:
            wanted = filter["status"]
            results = [r for r in results if r.get("status") == wanted]

        return results

    def delete_session(self, session_id: str) -> bool:
        """Remove the session JSON and any matching report file.

        Returns ``True`` when at least one of the two files existed and
        was removed; ``False`` when neither was present (including when
        the root directory has never been created). The two removals are
        independent so a stale ``.report.json`` left behind by an
        earlier crash is still cleaned up even when the session JSON has
        already been deleted.
        """
        if not self.root.exists():
            return False

        removed = False
        for path in (self._session_path(session_id), self._report_path(session_id)):
            try:
                os.remove(path)
                removed = True
            except FileNotFoundError:
                continue
            except OSError:
                # An unreadable-but-present file should not silently
                # masquerade as "no record existed"; surface it.
                raise
        return removed


def _to_dynamodb_item(value: Any) -> Any:
    """Recursively convert a session payload into DynamoDB-storable types.

    The boto3 resource API rejects ``float`` outright (``TypeError: Float
    types are not supported``), and a Mission session carries floats in
    ordinary places — criterion targets, observed metric values, budget
    limits. Floats go through ``Decimal(str(x))`` so the decimal string
    round-trips without binary artifacts; ``bool`` is checked first
    because it is an ``int`` subclass and must stay a DynamoDB ``BOOL``.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {key: _to_dynamodb_item(entry) for key, entry in value.items()}
    if isinstance(value, list):
        return [_to_dynamodb_item(entry) for entry in value]
    return value


#: Largest session the DynamoDB backend writes, as UTF-8 JSON. DynamoDB caps
#: an item at 400 KB and counts list and map elements with extra overhead, so
#: the budget leaves room for that.
DYNAMODB_SESSION_BUDGET_BYTES = 300 * 1024

#: Bulky per-iteration fields the DynamoDB backend drops first, oldest
#: iteration first: they are kept for the record, nothing in the loop reads
#: them back from an earlier iteration.
_BULKY_OBSERVATION_FIELDS = ("tool_results", "events", "errors")

#: What an iteration keeps once even its remaining record does not fit: what
#: the verdict cascade, the no-progress counter and the history need.
_STUB_FIELDS = (
    "iteration_index",
    "started_at",
    "ended_at",
    "verdict",
    "verdict_reason",
    "checkpoint_evaluated",
    "criteria_evaluation",
)


class SessionTooLargeError(ValueError):
    """A session does not fit in one DynamoDB item even after compaction."""


def _json_size(value: Any) -> int:
    return len(json.dumps(value, default=str, separators=(",", ":")).encode("utf-8"))


def _drop_bulky_fields(record: dict[str, Any]) -> None:
    """Replace an iteration's tool output with counts, in place."""
    dropped: dict[str, int] = {}
    observation = record.get("observation")
    if isinstance(observation, dict):
        for field in _BULKY_OBSERVATION_FIELDS:
            entries = observation.get(field)
            if isinstance(entries, list) and entries:
                dropped[f"observation.{field}"] = len(entries)
                observation[field] = []
    calls = record.get("script_call_log")
    if isinstance(calls, list) and calls:
        dropped["script_call_log.result_summary"] = len(calls)
        for call in calls:
            if isinstance(call, dict):
                call["result_summary"] = None
    if record.get("sampling_output"):
        dropped["sampling_output"] = 1
        record["sampling_output"] = ""
    if dropped:
        record["compacted"] = dropped


def _stub(record: dict[str, Any]) -> dict[str, Any]:
    stub = {field: record[field] for field in _STUB_FIELDS if field in record}
    stub["compacted"] = {"record": 1}
    return stub


def fit_dynamodb_session(session: dict[str, Any]) -> dict[str, Any]:
    """Return ``session`` bounded to :data:`DYNAMODB_SESSION_BUDGET_BYTES`.

    A whole session, every iteration included, is one DynamoDB item, and an
    item over 400 KB cannot be written. The engine saves after an
    iteration's tool calls ran, so a session past the limit used to fail
    every save and re-run the same tool calls on every ``mission_iterate``.
    When a session is over the budget, a copy is compacted, oldest iteration
    first and the newest one last: tool results, events, errors, script call
    results and sampling text are dropped (``compacted`` records what was
    dropped), then, if that is not enough, whole records are cut down to the
    fields the verdict cascade and the history need. The filesystem backend
    keeps everything. Raises :class:`SessionTooLargeError` when even that
    does not fit, before anything is written.
    """
    if _json_size(session) <= DYNAMODB_SESSION_BUDGET_BYTES:
        return session
    fitted = copy.deepcopy(session)
    iterations: list[dict[str, Any]] = fitted.get("iterations") or []
    base = _json_size({**fitted, "iterations": []})
    sizes = [_json_size(record) + 1 for record in iterations]
    for shrink in (_drop_bulky_fields, None):
        for index, record in enumerate(iterations):
            if base + sum(sizes) <= DYNAMODB_SESSION_BUDGET_BYTES:
                return fitted
            if shrink is None:
                iterations[index] = _stub(record)
            else:
                shrink(record)
            sizes[index] = _json_size(iterations[index]) + 1
    if base + sum(sizes) <= DYNAMODB_SESSION_BUDGET_BYTES:
        return fitted
    raise SessionTooLargeError(
        f"Mission session {session.get('session_id')!r} needs {(base + sum(sizes)) // 1024} KiB "
        f"after compaction, more than the {DYNAMODB_SESSION_BUDGET_BYTES // 1024} KiB a DynamoDB "
        "item can hold; complete or abort it, or use the filesystem backend"
    )


#: Days a finished session stays in the DynamoDB table before its TTL deletes
#: it when the global stack publishes no ``mission_state.retention_days`` (one
#: deployed by an earlier release): the config loader's default.
DEFAULT_SESSION_RETENTION_DAYS = 90

#: The largest ``mission_state.retention_days`` the config loader accepts.
_MAX_SESSION_RETENTION_DAYS = 3_650

#: The SSM parameter, under ``/{project}/``, holding ``mission_state.retention_days``.
_RETENTION_DAYS_PARAM_SUFFIX = "mission-state-retention-days"

#: The codes SSM answers ``GetParameter`` with when the caller may not read the
#: parameter, as in :mod:`mission.memory`.
_NOT_ALLOWED_ERROR_CODES = frozenset({"AccessDeniedException", "NotAuthorized"})


def _retention_days_value(raw: str) -> int | None:
    """``raw`` as a retention in days, an integer from 1 to 3650, or ``None``."""
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if 1 <= value <= _MAX_SESSION_RETENTION_DAYS else None


def _session_expiry(session: dict[str, Any], retention_days: int) -> int:
    """The ``ttl`` of a finished session: ``retention_days`` after it ended, in epoch seconds.

    Every path that finishes a session sets ``ended_at``; a session without a
    readable one counts from now. A timestamp without an offset is UTC.
    """
    ended_at = session.get("ended_at")
    try:
        ended = datetime.fromisoformat(ended_at) if isinstance(ended_at, str) else None
    except ValueError:
        ended = None
    if ended is None:
        ended = datetime.now(UTC)
    elif ended.tzinfo is None:
        ended = ended.replace(tzinfo=UTC)
    return int(ended.timestamp()) + retention_days * 86_400


def _from_dynamodb_item(value: Any) -> Any:
    """Recursively convert DynamoDB numbers back to plain ``int``/``float``.

    The resource API deserializes every ``N`` as :class:`~decimal.Decimal`;
    integral values become ``int`` and the rest ``float`` so a session
    loaded from DynamoDB is indistinguishable from one loaded from the
    filesystem backend's JSON (``version == SCHEMA_VERSION`` compares an
    ``int``, reports ``json.dumps`` the payload, comparisons stay numeric).
    """
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {key: _from_dynamodb_item(entry) for key, entry in value.items()}
    if isinstance(value, list):
        return [_from_dynamodb_item(entry) for entry in value]
    return value


class DynamoDBBackend:
    """DynamoDB-backed implementation of :class:`MissionStateBackend`.

    The unit suite never touches AWS from here (every boto3-facing method
    is excluded from coverage); the backend runs for real against the
    Floci emulator in ``tests/test_floci_mission_state.py``, over a table
    shaped exactly like the one ``gco/stacks/global_stack.py`` provisions.

    Item schema mirrors the :class:`SessionState` TypedDict one-to-one:
    the partition key is ``session_id`` and ``status`` plus ``created_at``
    feed a ``status-index`` GSI so :meth:`list_sessions` can filter by
    status without a full table scan. ``put_item`` is atomic by virtue
    of DynamoDB's single-item write semantics, so the temp-file dance
    used by :class:`FilesystemBackend` is unnecessary here. Numbers cross
    the wire through :func:`_to_dynamodb_item` / :func:`_from_dynamodb_item`
    so both backends hand the engine the same Python types.

    Table-name resolution is lazy: when the constructor's ``table_name``
    argument is ``None``, the table name is fetched from SSM at
    ``/{project_name}/missions-table-name`` on the first call that
    needs it (not at construction time). This matches the precedent
    pattern in ``cli/models.py`` and lets unit tests construct a
    ``DynamoDBBackend()`` on a host without AWS credentials without
    triggering an SSM call. The project name and the Region of the SSM
    lookup and of the table are the global stack's: ``project_name`` and
    ``region`` when given, else :mod:`mission.deployment` (the CLI's
    configuration, ``GCO_PROJECT_NAME`` / ``GCO_GLOBAL_REGION``, then
    cdk.json ``project_name`` and ``deployment_regions.global``). They used
    to come from ``GCO_PROJECT_NAME`` (default ``"gco"``) and the caller's
    default Region, which missed the table of any other project, or of a
    global Region other than the caller's default.

    The SSM lookup goes through :func:`gco.services.aws_ssm.get_ssm_parameter`,
    the shared helper that consolidates the pattern previously duplicated
    across ``cli/models.py``, ``cli/analytics_user_mgmt.py``, and
    ``gco/services/health_monitor.py``. Putting the helper under
    ``gco/services/`` (rather than ``cli/aws_client.py``) keeps
    ``gco_mcp/`` free of the forbidden ``mcp -> cli`` import edge while
    still letting every backend share one implementation.

    A session saved in a finished status (:data:`TERMINAL_STATES`) carries
    ``ttl``, the table's TTL attribute: ``retention_days`` (else
    ``mission_state.retention_days``, from the SSM parameter
    ``/{project_name}/mission-state-retention-days``) after its
    ``ended_at``, so DynamoDB deletes it then. A session in any other status
    is written without one, so it never expires.
    """

    def __init__(
        self,
        table_name: str | None = None,
        *,
        project_name: str | None = None,
        region: str | None = None,
        retention_days: int | None = None,
    ) -> None:
        self._table_name: str | None = table_name
        self._project_name = project_name
        self._region = region
        self._retention_days = retention_days
        self._table: Any = None  # boto3 Table resource, lazily constructed

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #

    def _resolve_table_name(self) -> str:
        """Return the cached table name, fetching from SSM on first call.

        Reads ``/{project_name}/missions-table-name`` in the global
        Region. The value is cached on the instance so subsequent method
        calls do not re-hit SSM.
        """
        if self._table_name is not None:
            return self._table_name

        from gco.services.aws_ssm import get_ssm_parameter

        param_name = f"/{deployment.project_name(self._project_name)}/missions-table-name"
        self._table_name = get_ssm_parameter(
            param_name, region=deployment.global_region(self._region)
        )
        return self._table_name

    def _get_table(self) -> Any:
        """Return the cached ``boto3`` Table resource, building it lazily."""
        if self._table is not None:
            return self._table

        import boto3

        region = deployment.global_region(self._region)
        self._table = boto3.resource("dynamodb", region_name=region).Table(
            self._resolve_table_name()
        )
        return self._table

    def _resolve_retention_days(self) -> int:
        """Return the days a finished session stays, fetched from SSM on first use.

        Reads ``/{project_name}/mission-state-retention-days`` in the global
        Region, which the global stack publishes from
        ``mission_state.retention_days``. The setting never fails a save:

        * a parameter that does not exist (a global stack deployed by an
          earlier release) reads as :data:`DEFAULT_SESSION_RETENTION_DAYS`;
        * so does one the caller may not read, and one that holds anything
          but an integer from 1 to 3650, each with a warning;
        * any other failure (throttling, an unreachable endpoint) uses the
          default for this save, with a warning, and the next save asks
          again.

        Every outcome but the last is cached on the backend.
        """
        if self._retention_days is not None:
            return self._retention_days

        from botocore.exceptions import BotoCoreError, ClientError

        from gco.services.aws_ssm import get_ssm_parameter

        param_name = (
            f"/{deployment.project_name(self._project_name)}/{_RETENTION_DAYS_PARAM_SUFFIX}"
        )
        default = DEFAULT_SESSION_RETENTION_DAYS
        try:
            raw = get_ssm_parameter(param_name, region=deployment.global_region(self._region))
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code")
            if code == "ParameterNotFound":
                self._retention_days = default
            elif code in _NOT_ALLOWED_ERROR_CODES:
                logger.warning(
                    "Not allowed to read SSM parameter %s (%s); finished Mission sessions "
                    "expire after the default %d days. Allow ssm:GetParameter on it for "
                    "mission_state.retention_days to take effect.",
                    param_name,
                    code,
                    default,
                )
                self._retention_days = default
            else:
                logger.warning(
                    "Could not read SSM parameter %s (%s); this finished Mission session "
                    "expires after the default %d days, and the next save reads it again",
                    param_name,
                    code,
                    default,
                )
            return default
        except BotoCoreError as err:
            logger.warning(
                "Could not reach SSM for %s (%s); this finished Mission session expires after "
                "the default %d days, and the next save reads it again",
                param_name,
                type(err).__name__,
                default,
            )
            return default
        value = _retention_days_value(raw)
        if value is None:
            logger.warning(
                "SSM parameter %s holds %r, not an integer from 1 to %d; finished Mission "
                "sessions expire after the default %d days",
                param_name,
                raw,
                _MAX_SESSION_RETENTION_DAYS,
                default,
            )
            value = default
        self._retention_days = value
        return value

    def _session_item(self, session: SessionState) -> dict[str, Any]:
        """Return the DynamoDB item :meth:`save_session` writes for ``session``.

        The session is stripped of private fields and compacted to the item
        budget (:func:`fit_dynamodb_session`). One in a finished status gets
        ``ttl`` (:func:`_session_expiry`); one in any other status gets none,
        and a ``ttl`` its payload still carries is dropped, so a session that
        is not finished never expires.
        """
        from .validation import strip_private_fields

        item = fit_dynamodb_session(strip_private_fields(session))
        item.pop("ttl", None)
        if item.get("status") in TERMINAL_STATES:
            item["ttl"] = _session_expiry(item, self._resolve_retention_days())
        return cast("dict[str, Any]", _to_dynamodb_item(item))

    # ------------------------------------------------------------------ #
    # protocol methods
    # ------------------------------------------------------------------ #

    def load_session(self, session_id: str) -> SessionState | None:  # pragma: no cover - DynamoDB
        """Fetch the session via ``get_item`` keyed on ``session_id``."""
        table = self._get_table()
        response = table.get_item(Key={"session_id": session_id})
        raw = response.get("Item")
        if raw is None:
            return None
        item = _from_dynamodb_item(raw)
        # The TTL attribute is the table's, not part of the session payload.
        item.pop("ttl", None)
        if item.get("version") != SCHEMA_VERSION:
            logger.warning(
                "Refusing to load Mission session %s: unsupported schema version %r",
                session_id,
                item.get("version"),
            )
            return None
        return cast("SessionState", item)

    def save_session(self, session: SessionState) -> None:
        """Persist the session via ``put_item`` (atomic single-item write).

        Defense-in-depth strip — same rationale as
        :meth:`FilesystemBackend.save_session`. DynamoDB serialises
        through boto3's own type-converter, which raises
        :class:`TypeError` on an :class:`ast.Expression` just like
        the JSON path; stripping here keeps both backends symmetric.
        A session over the item budget is compacted first
        (:func:`fit_dynamodb_session`); one that cannot fit raises
        :class:`SessionTooLargeError` without writing. A session in a
        finished status is written with its ``ttl`` (:meth:`_session_item`).
        """
        item = self._session_item(session)
        table = self._get_table()
        table.put_item(Item=item)

    def list_sessions(self, filter: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Return summary dicts via the ``status-index`` GSI.

        When ``filter`` provides a ``status`` key, the call uses the GSI
        partition key directly. With no filter (or any other filter
        shape), this stub falls back to a table ``scan`` so that the
        method still returns the same summary shape as
        :meth:`FilesystemBackend.list_sessions`.

        DynamoDB returns at most 1 MB per ``query`` / ``scan`` call, with a
        ``LastEvaluatedKey`` when more remains, so both paths follow that key
        (as ``ExclusiveStartKey``) until a page arrives without one.
        """
        from boto3.dynamodb.conditions import Key

        table = self._get_table()
        request: dict[str, Any] = {}
        read = table.scan
        if filter and "status" in filter:
            read = table.query
            request = {
                "IndexName": "status-index",
                "KeyConditionExpression": Key("status").eq(filter["status"]),
            }
        items: list[Any] = []
        while True:
            response = read(**request)
            items.extend(response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            request["ExclusiveStartKey"] = last_key

        return [
            {
                "session_id": item.get("session_id"),
                "status": item.get("status"),
                "created_at": item.get("created_at"),
                "iteration_count": len(item.get("iterations", []) or []),
            }
            for item in _from_dynamodb_item(list(items))
        ]

    def delete_session(self, session_id: str) -> bool:  # pragma: no cover - DynamoDB
        """Delete the session via ``delete_item`` (idempotent).

        Uses ``ReturnValues="ALL_OLD"`` so the call can distinguish a
        successful deletion from a no-op on a missing key, matching the
        :class:`FilesystemBackend` semantics where the return value
        signals whether anything was actually removed.
        """
        table = self._get_table()
        response = table.delete_item(
            Key={"session_id": session_id},
            ReturnValues="ALL_OLD",
        )
        return response.get("Attributes") is not None


# ---------------------------------------------------------------------- #
# resolver
# ---------------------------------------------------------------------- #

# Recognised values for the ``GCO_MISSION_STATE_BACKEND`` env var. Anything
# outside this set normalises to ``"filesystem"`` — same fallback rule as
# the ``GCO_MCP_TOOL_SEARCH`` precedent in ``gco_mcp/server.py``.
_BACKEND_VALUES = frozenset({"filesystem", "dynamodb"})

# Cached backend instance, populated on first call to ``get_backend()``.
# ``GCO_MISSION_STATE_BACKEND`` is resolved once at first use and the
# resulting instance is reused for every subsequent call. Env vars do not
# change at runtime in practice, and a shared instance keeps the
# ``FilesystemBackend._root_initialized`` cache hot across callers — the
# same module-load resolution pattern used for ``GCO_MCP_TOOL_SEARCH`` in
# ``gco_mcp/server.py``.
_BACKEND_INSTANCE: MissionStateBackend | None = None


def get_backend() -> MissionStateBackend:
    """Return the configured Mission state backend, lazily constructed.

    Reads ``GCO_MISSION_STATE_BACKEND`` on first call. Recognised values
    are ``"filesystem"`` (default) and ``"dynamodb"``; any other value
    logs a single warning naming the unrecognised input and falls back
    to :class:`FilesystemBackend`, matching the unknown-value handling
    for ``GCO_MCP_TOOL_SEARCH`` in ``gco_mcp/server.py``. The resolved
    backend is cached at module scope so subsequent calls return the
    same instance.
    """
    global _BACKEND_INSTANCE
    if _BACKEND_INSTANCE is not None:
        return _BACKEND_INSTANCE

    raw = os.environ.get("GCO_MISSION_STATE_BACKEND", "filesystem").strip().lower()
    if raw == "dynamodb":
        _BACKEND_INSTANCE = DynamoDBBackend()
    elif raw == "filesystem":
        _BACKEND_INSTANCE = FilesystemBackend()
    else:
        logger.warning(
            "Unrecognised GCO_MISSION_STATE_BACKEND value %r; falling back to filesystem",
            raw,
        )
        _BACKEND_INSTANCE = FilesystemBackend()
    return _BACKEND_INSTANCE
