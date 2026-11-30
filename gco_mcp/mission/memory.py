"""Mission-memory store over the DynamoDB vector index.

:class:`MissionMemoryStore` is the runtime client for the
``{project}-mission-memory`` table provisioned by
``gco/stacks/global_stack.py`` when ``mission_memory.enabled`` is set:
one memory item per completed Mission session, searchable by directive
similarity through the ``directive-embedding-index`` vector index.

Three operations:

* :meth:`MissionMemoryStore.write_memory` — embed the session's
  directive and ``PutItem`` the memory record (verdict, lessons,
  followups, provenance).
* :meth:`MissionMemoryStore.search_similar` — embed a query directive
  and ``SearchVectors`` the index for the closest past missions.
* :meth:`MissionMemoryStore.list_memories` — ``Scan`` the base table
  for summaries (no embedding involved), newest completion first.

Resolution conventions, copied from their precedents:

* **Region** follows the store convention documented in
  ``gco/services/template_store.py``: ``DYNAMODB_REGION`` →
  ``GLOBAL_REGION`` → ``AWS_REGION``, else the SDK default chain.
* **Table / index names** resolve lazily from SSM
  (``/{project}/mission-memory-table-name`` and
  ``/{project}/mission-memory-index-name``) on first use and are cached
  on the instance — the same shape as
  :meth:`mcp.mission.state.DynamoDBBackend._resolve_table_name`. The
  SSM lookup goes through :func:`gco.services.aws_ssm.get_ssm_parameter`
  because ``gco_mcp/`` must not import ``cli/``.
* **Settings** resolve the same way from the parameters the global stack
  publishes next to the names: ``/{project}/mission-memory-top-k``
  (``mission_memory.top_k``, how many past missions a search returns
  when its caller names no count) on the first such search, and
  ``/{project}/mission-memory-retention-days``
  (``mission_memory.retention_days``, the TTL window of each item
  written) on the first write. A global stack deployed by an earlier
  release publishes neither, so a missing parameter reads as
  :data:`DEFAULT_TOP_K` or :data:`DEFAULT_RETENTION_DAYS`, and so does one
  the caller is not allowed to read (an IAM policy written for an earlier
  release grants ``ssm:GetParameter`` on the table and index names only),
  with one warning that names it. The names are required; the settings are not.

Request-shape gotcha, verified against the botocore service model:
``SearchVectors``' ``SearchVector`` parameter is a **plain list** of
``{"N": "..."}`` attribute values. The ``{"L": [...]}`` wrapper is only
for writing ``directive_embedding`` on an item.

Failure contract: infrastructure that is absent or not yet queryable —
table or index missing, index still backfilling, SSM parameter never
published because the feature is disabled, no credentials, endpoint
unreachable — raises :class:`MissionMemoryUnavailableError`; everything
else raises :class:`MissionMemoryError`. ``SearchVectors`` errors while
the index is backfilling, so that case is deliberately part of
"unavailable", not a hard failure. A settings parameter the caller may not
read is neither: the default applies. Callers on the engine path swallow
both (memory is best-effort and must never fail a mission); the CLI
surfaces the message.

Search counts run from 1 to :data:`gco.vector_search.SEARCH_VECTORS_MAX_TOP_K`
(100), the most results one ``SearchVectors`` request returns. The service
rejects a larger ``TopK`` with the ``ValidationException`` a backfilling index
answers, which would read as "unavailable", so a count a caller passes outside
that range raises :class:`MissionMemoryError` before any SSM or embedding
call, and a published ``top_k`` outside it raises it like any other malformed
setting.

The runtime defaults below mirror the config loader's ``mission_memory``
defaults, and ``tests/test_mission_memory_runtime.py`` asserts they
agree. The vector width has one home,
:data:`gco.bedrock.MISSION_MEMORY_EMBEDDING_DIMENSIONS`: the global stack
creates the index at it and the store embeds at it. It is a one-way door:
immutable after index creation, and query vectors must come from the
same model at the same width.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from gco.bedrock import MISSION_MEMORY_EMBEDDING_DIMENSIONS, get_default_embedding_model_id
from gco.vector_search import SEARCH_VECTORS_MAX_TOP_K

from . import deployment
from .embeddings import embed_text

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "DEFAULT_TOP_K",
    "MEMORY_SCHEMA_VERSION",
    "MissionMemoryError",
    "MissionMemoryStore",
    "MissionMemoryUnavailableError",
]

#: Memory-item schema version, deliberately independent of the mission
#: session ``SCHEMA_VERSION`` — the two payloads evolve separately.
MEMORY_SCHEMA_VERSION = "1"

#: The ``mission_memory`` settings Mission uses when the global stack does
#: not publish them (one deployed by an earlier release, which always used
#: these): the config loader's defaults.
DEFAULT_TOP_K = 3
DEFAULT_RETENTION_DAYS = 365

#: Region variables read first — the convention shared by every DynamoDB
#: store in the tree (see ``gco/services/template_store.py``). After them
#: comes the global stack's Region (:func:`mission.deployment.global_region`),
#: then ``AWS_REGION``.
_REGION_ENV_ORDER = ("DYNAMODB_REGION", "GLOBAL_REGION")

_TABLE_NAME_PARAM_SUFFIX = "mission-memory-table-name"
_INDEX_NAME_PARAM_SUFFIX = "mission-memory-index-name"
_TOP_K_PARAM_SUFFIX = "mission-memory-top-k"
_RETENTION_DAYS_PARAM_SUFFIX = "mission-memory-retention-days"

#: The codes SSM answers ``GetParameter`` with when the caller is not allowed
#: to read the parameter: ``AccessDeniedException`` (no IAM policy allows
#: ``ssm:GetParameter`` on it, or an SCP, permissions boundary or VPC endpoint
#: policy denies it) and ``NotAuthorized``, the two authorization errors in
#: Systems Manager's common errors
#: (https://docs.aws.amazon.com/systems-manager/latest/APIReference/CommonErrors.html).
#: ``GetParameter``'s own modeled errors name no other.
_NOT_ALLOWED_ERROR_CODES = frozenset({"AccessDeniedException", "NotAuthorized"})

_UNAVAILABLE_HINT = (
    "mission memory is unavailable — the table or index may not be "
    "provisioned (deploy with mission_memory.enabled: true), or the "
    "vector index may still be backfilling"
)


class MissionMemoryError(RuntimeError):
    """A mission-memory operation failed."""


class MissionMemoryUnavailableError(MissionMemoryError):
    """The mission-memory infrastructure is absent or not yet queryable.

    Raised for the degradable cases: table/index not provisioned, SSM
    name parameters never published, the vector index still backfilling
    after creation, missing credentials, or an unreachable endpoint.
    Engine callers treat this as "no prior context"; the CLI shows the
    message so an operator can tell "nothing similar" from "not there".
    """


def _resolve_region() -> str | None:
    """Return the Region of the mission-memory table and its SSM parameters.

    ``DYNAMODB_REGION``, then ``GLOBAL_REGION``, then the global stack's
    Region (the CLI's configuration, ``GCO_GLOBAL_REGION``, cdk.json
    ``deployment_regions.global``), then ``AWS_REGION``. ``None`` lets boto3
    fall through to its own default chain. The global Region used to be
    skipped, so an operator whose default Region was not the global one
    could not reach the table.
    """
    for env_var in _REGION_ENV_ORDER:
        value = os.environ.get(env_var)
        if value:
            return value
    return deployment.global_region() or os.environ.get("AWS_REGION") or None


def _plain(value: Any) -> Any:
    """Recursively convert boto3-deserialized values to JSON-friendly types.

    ``TypeDeserializer`` yields :class:`decimal.Decimal` for every
    ``N``; integral values become ``int`` and the rest ``float`` so the
    CLI and prompt builders can ``json.dumps`` results directly.
    """
    from decimal import Decimal

    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, list):
        return [_plain(entry) for entry in value]
    if isinstance(value, dict):
        return {key: _plain(entry) for key, entry in value.items()}
    return value


def _number_attr(value: float) -> dict[str, str]:
    """Render one vector component as a DynamoDB number attribute value."""
    return {"N": repr(float(value))}


def _positive_int(text: str, maximum: int | None = None) -> int | None:
    """Return ``text`` as a positive integer, or ``None`` when it is not one.

    With ``maximum``, an integer above it is ``None`` too.
    """
    try:
        value = int(text)
    except ValueError:
        return None
    if value < 1 or (maximum is not None and value > maximum):
        return None
    return value


def _search_count(top_k: int) -> int:
    """Return ``top_k`` as the ``TopK`` of a search, or raise :class:`MissionMemoryError`.

    ``SearchVectors`` returns at most :data:`SEARCH_VECTORS_MAX_TOP_K` results
    and rejects a larger ``TopK`` with the error a backfilling index answers,
    so a count outside 1 to that limit is refused here, before any call.
    """
    count = int(top_k)
    if not 1 <= count <= SEARCH_VECTORS_MAX_TOP_K:
        raise MissionMemoryError(
            f"top_k must be from 1 to {SEARCH_VECTORS_MAX_TOP_K}, got {top_k!r}: DynamoDB's "
            f"SearchVectors returns at most {SEARCH_VECTORS_MAX_TOP_K} results per request"
        )
    return count


class MissionMemoryStore:
    """Runtime client for the mission-memory table and its vector index.

    Constructor arguments exist for tests and for callers that already
    know the deployed names or settings; with no arguments every name and
    setting resolves lazily from SSM on first use, so constructing a store
    on a host without AWS credentials is free.

    Args:
        table_name: Table name override; ``None`` resolves from SSM.
        index_name: Vector-index name override; ``None`` resolves from SSM.
        project_name: Project override for the SSM parameter names;
            ``None`` follows :func:`mission.deployment.project_name`.
        region: Region override; ``None`` follows ``DYNAMODB_REGION`` →
            ``GLOBAL_REGION`` → the global stack's Region →
            ``AWS_REGION``, then the SDK default chain.
        embedding_model_id: Embedding model override; ``None`` resolves
            the checked-in default lazily on first embed.
        dimensions: Requested embedding width. The default is the width
            the global stack creates the index at, the only one that fits
            it (one-way door); tests pass short widths.
        top_k: How many past missions a search returns when its caller
            names no count, from 1 to :data:`SEARCH_VECTORS_MAX_TOP_K`;
            ``None`` resolves ``mission_memory.top_k`` from SSM on the first
            such search (:data:`DEFAULT_TOP_K` when the parameter is missing
            or the caller may not read it).
        retention_days: TTL window, in days, written on new memory items;
            ``None`` resolves ``mission_memory.retention_days`` from SSM
            on the first write (:data:`DEFAULT_RETENTION_DAYS` when the
            parameter is missing or the caller may not read it).

    Raises:
        MissionMemoryError: ``top_k`` is outside 1 to
            :data:`SEARCH_VECTORS_MAX_TOP_K`.
    """

    def __init__(
        self,
        table_name: str | None = None,
        index_name: str | None = None,
        *,
        project_name: str | None = None,
        region: str | None = None,
        embedding_model_id: str | None = None,
        dimensions: int = MISSION_MEMORY_EMBEDDING_DIMENSIONS,
        top_k: int | None = None,
        retention_days: int | None = None,
    ) -> None:
        self._table_name = table_name
        self._index_name = index_name
        self._project_name = project_name
        self._region = region
        self._embedding_model_id = embedding_model_id
        self._dimensions = int(dimensions)
        self._top_k = None if top_k is None else _search_count(top_k)
        self._retention_days = None if retention_days is None else int(retention_days)
        self._client: Any = None

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #

    def _resolve_ssm_name(self, suffix: str) -> str:
        """Fetch ``/{project}/{suffix}`` from SSM, mapping absence to unavailable."""
        from botocore.exceptions import BotoCoreError, ClientError

        from gco.services.aws_ssm import get_ssm_parameter

        param_name = f"/{deployment.project_name(self._project_name)}/{suffix}"
        try:
            return get_ssm_parameter(param_name, region=self._region or _resolve_region())
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code")
            if code == "ParameterNotFound":
                raise MissionMemoryUnavailableError(
                    f"SSM parameter {param_name} not found — {_UNAVAILABLE_HINT}"
                ) from err
            raise MissionMemoryError(f"SSM lookup for {param_name} failed: {err}") from err
        except BotoCoreError as err:
            # Covers NoCredentialsError and endpoint-unreachable faults.
            raise MissionMemoryUnavailableError(
                f"SSM unreachable resolving {param_name} — {_UNAVAILABLE_HINT}"
            ) from err

    def _resolve_table_name(self) -> str:
        """Return the cached table name, fetching from SSM on first call."""
        if self._table_name is None:
            self._table_name = self._resolve_ssm_name(_TABLE_NAME_PARAM_SUFFIX)
        return self._table_name

    def _resolve_index_name(self) -> str:
        """Return the cached index name, fetching from SSM on first call."""
        if self._index_name is None:
            self._index_name = self._resolve_ssm_name(_INDEX_NAME_PARAM_SUFFIX)
        return self._index_name

    def _resolve_ssm_setting(self, suffix: str, default: int, maximum: int | None = None) -> int:
        """Return the positive integer at ``/{project}/{suffix}``, or ``default``.

        A parameter that does not exist reads as ``default``: a global stack
        deployed by an earlier release publishes no settings. So does one the
        caller is not allowed to read (:data:`_NOT_ALLOWED_ERROR_CODES`), with
        a warning that names it: the settings are optional, and an IAM policy
        written for an earlier release grants ``ssm:GetParameter`` on the table
        and index names only. The caller caches the result, so a store warns
        once per setting. Other SSM failures map as in
        :meth:`_resolve_ssm_name`, and a value that is not a positive integer,
        or is above ``maximum``, raises :class:`MissionMemoryError`.
        """
        from botocore.exceptions import BotoCoreError, ClientError

        from gco.services.aws_ssm import get_ssm_parameter

        param_name = f"/{deployment.project_name(self._project_name)}/{suffix}"
        try:
            raw = get_ssm_parameter(param_name, region=self._region or _resolve_region())
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code")
            if code == "ParameterNotFound":
                return default
            if code in _NOT_ALLOWED_ERROR_CODES:
                logger.warning(
                    "Not allowed to read SSM parameter %s (%s); mission memory uses the "
                    "default, %d. Allow ssm:GetParameter on it for the configured value "
                    "to take effect.",
                    param_name,
                    code,
                    default,
                )
                return default
            raise MissionMemoryError(f"SSM lookup for {param_name} failed: {err}") from err
        except BotoCoreError as err:
            # Covers NoCredentialsError and endpoint-unreachable faults.
            raise MissionMemoryUnavailableError(
                f"SSM unreachable resolving {param_name} — {_UNAVAILABLE_HINT}"
            ) from err
        value = _positive_int(raw, maximum)
        if value is None:
            expected = (
                "a positive integer" if maximum is None else f"an integer from 1 to {maximum}"
            )
            raise MissionMemoryError(f"SSM parameter {param_name} holds {raw!r}, not {expected}")
        return value

    def _resolve_top_k(self) -> int:
        """Return the cached default search count, fetching from SSM on first call.

        The published value must be a count ``SearchVectors`` accepts, from 1
        to :data:`SEARCH_VECTORS_MAX_TOP_K`.
        """
        if self._top_k is None:
            self._top_k = self._resolve_ssm_setting(
                _TOP_K_PARAM_SUFFIX, DEFAULT_TOP_K, maximum=SEARCH_VECTORS_MAX_TOP_K
            )
        return self._top_k

    def _resolve_retention_days(self) -> int:
        """Return the cached TTL window in days, fetching from SSM on first call."""
        if self._retention_days is None:
            self._retention_days = self._resolve_ssm_setting(
                _RETENTION_DAYS_PARAM_SUFFIX, DEFAULT_RETENTION_DAYS
            )
        return self._retention_days

    def _get_client(self) -> Any:
        """Return the cached low-level ``dynamodb`` client, building it lazily."""
        if self._client is None:
            import boto3

            self._client = boto3.client("dynamodb", region_name=self._region or _resolve_region())
        return self._client

    def _resolved_embedding_model_id(self) -> str:
        """Return the embedding model id, resolving the default lazily."""
        if self._embedding_model_id is None:
            self._embedding_model_id = get_default_embedding_model_id()
        return self._embedding_model_id

    def _embed(self, text: str) -> list[float]:
        """Embed ``text`` at the configured width and guard the one-way door."""
        vector = embed_text(
            text,
            model_id=self._resolved_embedding_model_id(),
            dimensions=self._dimensions,
        )
        if len(vector) != self._dimensions:
            raise MissionMemoryError(
                f"embedding width {len(vector)} does not match the configured "
                f"index width {self._dimensions}; the model "
                f"{self._resolved_embedding_model_id()!r} ignored the requested "
                "dimensions — mission memory needs an embedding model that "
                f"returns {self._dimensions}-wide vectors (the deployed index "
                "cannot change width)"
            )
        return vector

    # ------------------------------------------------------------------ #
    # operations
    # ------------------------------------------------------------------ #

    def write_memory(
        self,
        session: Mapping[str, Any],
        verdict: str,
        reason: str,
        lessons: str,
        followups: list[str],
    ) -> None:
        """Embed the session's directive and persist one memory item.

        The item's DynamoDB TTL is ``mission_memory.retention_days`` after
        the write.

        Args:
            session: The terminal session payload — canonically a
                :class:`mcp.mission.types.SessionState`, but any mapping
                carrying ``session_id`` / ``directive_text`` (plus the
                optional ``criteria`` / ``tool_allowlist`` /
                ``iterations`` / ``created_at`` / ``ended_at`` fields)
                works, which is what lets the backfill command replay
                Final_Reports.
            verdict: Terminal verdict label (``complete`` | ``terminate``).
            reason: Terminal verdict reason.
            lessons: The report's lessons paragraph — the sampled
                overlay when one was produced, else the templated text.
            followups: The report's recommended followups.

        Raises:
            MissionMemoryUnavailableError: Table absent / feature not
                provisioned / no credentials / endpoint unreachable.
            MissionMemoryError: Any other write failure.
            EmbeddingError: Propagated from the embedding call; callers
                on the engine path swallow it like the rest.
        """
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            NoCredentialsError,
            PartialCredentialsError,
        )

        # Resolve the table name before embedding: on a deployment without
        # the feature the SSM lookup raises MissionMemoryUnavailableError
        # cheaply, so a disabled stack never pays a Bedrock embedding call
        # just to discover there is nowhere to write.
        table_name = self._resolve_table_name()
        retention_days = self._resolve_retention_days()

        directive = str(session.get("directive_text") or "")
        vector = self._embed(directive)

        completed_at = str(session.get("ended_at") or datetime.now(UTC).isoformat())
        criteria = session.get("criteria") or []
        item: dict[str, Any] = {
            "session_id": {"S": str(session["session_id"])},
            "directive": {"S": directive},
            "directive_embedding": {"L": [_number_attr(v) for v in vector]},
            "lessons": {"S": str(lessons)},
            "recommended_followups": {"L": [{"S": str(f)} for f in followups]},
            "final_verdict": {"S": str(verdict)},
            "verdict_reason": {"S": str(reason)},
            "iteration_count": {"N": str(len(session.get("iterations") or []))},
            "criteria_summary": {"L": [{"S": str(c.get("criterion_id", ""))} for c in criteria]},
            "tool_allowlist": {"L": [{"S": str(t)} for t in session.get("tool_allowlist") or []]},
            "created_at": {"S": str(session.get("created_at") or "")},
            "completed_at": {"S": completed_at},
            "embedding_model_id": {"S": self._resolved_embedding_model_id()},
            "embedding_dimensions": {"N": str(len(vector))},
            "schema_version": {"S": MEMORY_SCHEMA_VERSION},
            "ttl": {"N": str(int(time.time()) + retention_days * 86400)},
        }

        try:
            self._get_client().put_item(TableName=table_name, Item=item)
        except (NoCredentialsError, PartialCredentialsError) as err:
            raise MissionMemoryUnavailableError(
                f"no AWS credentials — {_UNAVAILABLE_HINT}"
            ) from err
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code")
            if code == "ResourceNotFoundException":
                raise MissionMemoryUnavailableError(
                    f"table {self._table_name!r} not found — {_UNAVAILABLE_HINT}"
                ) from err
            raise MissionMemoryError(f"mission-memory write failed: {err}") from err
        except BotoCoreError as err:
            raise MissionMemoryUnavailableError(
                f"DynamoDB unreachable — {_UNAVAILABLE_HINT}"
            ) from err

    def search_similar(
        self,
        directive: str,
        top_k: int | None = None,
        final_verdict: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the closest past missions to ``directive``.

        Args:
            directive: Query text; embedded with the same model and
                width the index was built for.
            top_k: Number of results to request, from 1 to
                :data:`SEARCH_VECTORS_MAX_TOP_K`. ``None`` requests the
                deployment's ``mission_memory.top_k`` (see
                :meth:`_resolve_top_k`).
            final_verdict: When set, an inline equality filter on the
                memory item's ``final_verdict`` (``complete`` |
                ``terminate``) — the one attribute the index declares as
                an ``INLINE_FILTER``.

        Returns:
            A list of plain dicts — the index's ``INCLUDE`` projection
            (``directive``, ``lessons``, ``recommended_followups``,
            ``final_verdict``, ``verdict_reason``, ``iteration_count``,
            ``completed_at``) plus ``session_id`` and a float ``score``
            (the distance-function score reported by DynamoDB).

        Raises:
            MissionMemoryUnavailableError: Table/index absent, index
                still backfilling, no credentials, or endpoint
                unreachable.
            MissionMemoryError: ``top_k`` outside 1 to
                :data:`SEARCH_VECTORS_MAX_TOP_K`, before any call, or any
                other failure.
            EmbeddingError: Propagated from the embedding call.
        """
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            NoCredentialsError,
            PartialCredentialsError,
        )

        requested_count = None if top_k is None else _search_count(top_k)

        # Resolve names before embedding — same rationale as write_memory:
        # a deployment without the feature fails fast on the SSM lookup
        # instead of paying an embedding call first.
        table_name = self._resolve_table_name()
        index_name = self._resolve_index_name()
        result_count = self._resolve_top_k() if requested_count is None else requested_count

        vector = self._embed(directive)

        # Request-shape gotcha: SearchVector is a plain list of number
        # attribute values — the {"L": ...} wrapper is a write-side shape.
        request: dict[str, Any] = {
            "TableName": table_name,
            "IndexName": index_name,
            "SearchVector": [_number_attr(v) for v in vector],
            "TopK": result_count,
        }
        if final_verdict is not None:
            request["SearchConditionExpression"] = "final_verdict = :final_verdict"
            request["ExpressionAttributeValues"] = {":final_verdict": {"S": str(final_verdict)}}

        try:
            response = self._get_client().search_vectors(**request)
        except (NoCredentialsError, PartialCredentialsError) as err:
            raise MissionMemoryUnavailableError(
                f"no AWS credentials — {_UNAVAILABLE_HINT}"
            ) from err
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code")
            if code in ("ResourceNotFoundException", "ValidationException"):
                # ValidationException is what SearchVectors answers while
                # the index is still backfilling after creation.
                raise MissionMemoryUnavailableError(
                    f"SearchVectors failed ({code}) — {_UNAVAILABLE_HINT}: {err}"
                ) from err
            raise MissionMemoryError(f"mission-memory search failed: {err}") from err
        except BotoCoreError as err:
            raise MissionMemoryUnavailableError(
                f"DynamoDB unreachable — {_UNAVAILABLE_HINT}"
            ) from err

        from boto3.dynamodb.types import TypeDeserializer

        deserializer = TypeDeserializer()
        results: list[dict[str, Any]] = []
        for entry in response.get("SearchResults", []):
            item = {
                key: _plain(deserializer.deserialize(value))
                for key, value in (entry.get("Item") or {}).items()
            }
            # Defensive: the INCLUDE projection excludes the vector, but a
            # recreated index with a different projection must not bloat
            # prompts or CLI output with a thousand floats.
            item.pop("directive_embedding", None)
            score = entry.get("Score")
            if score is not None:
                item["score"] = float(score)
            results.append(item)
        return results

    def list_memories(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return memory-item summaries, most recently completed first.

        Backs ``gco mission memory list``: a paginated ``Scan`` over the
        base table (the vector index's ``SearchVectors`` is a similarity
        query, not a listing API) projecting only the summary fields —
        the embedding vector never leaves DynamoDB. The table holds one
        small item per completed mission, so a full scan is cheap at
        this scale.

        Args:
            limit: Maximum summaries to return after sorting by
                ``completed_at`` descending. Must be positive.

        Raises:
            MissionMemoryUnavailableError: Table absent / feature not
                provisioned / no credentials / endpoint unreachable.
            MissionMemoryError: ``limit`` < 1 or any other failure.
        """
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            NoCredentialsError,
            PartialCredentialsError,
        )

        if int(limit) < 1:
            raise MissionMemoryError(f"limit must be a positive integer, got {limit!r}")

        table_name = self._resolve_table_name()
        projection = (
            "session_id, directive, final_verdict, verdict_reason, "
            "iteration_count, created_at, completed_at, embedding_model_id"
        )

        from boto3.dynamodb.types import TypeDeserializer

        deserializer = TypeDeserializer()
        items: list[dict[str, Any]] = []
        exclusive_start_key: dict[str, Any] | None = None
        try:
            while True:
                request: dict[str, Any] = {
                    "TableName": table_name,
                    "ProjectionExpression": projection,
                }
                if exclusive_start_key is not None:
                    request["ExclusiveStartKey"] = exclusive_start_key
                response = self._get_client().scan(**request)
                items.extend(
                    {key: _plain(deserializer.deserialize(value)) for key, value in raw.items()}
                    for raw in response.get("Items", [])
                )
                exclusive_start_key = response.get("LastEvaluatedKey")
                if not exclusive_start_key:
                    break
        except (NoCredentialsError, PartialCredentialsError) as err:
            raise MissionMemoryUnavailableError(
                f"no AWS credentials — {_UNAVAILABLE_HINT}"
            ) from err
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code")
            if code == "ResourceNotFoundException":
                raise MissionMemoryUnavailableError(
                    f"table {self._table_name!r} not found — {_UNAVAILABLE_HINT}"
                ) from err
            raise MissionMemoryError(f"mission-memory list failed: {err}") from err
        except BotoCoreError as err:
            raise MissionMemoryUnavailableError(
                f"DynamoDB unreachable — {_UNAVAILABLE_HINT}"
            ) from err

        items.sort(key=lambda item: str(item.get("completed_at") or ""), reverse=True)
        return items[: int(limit)]
