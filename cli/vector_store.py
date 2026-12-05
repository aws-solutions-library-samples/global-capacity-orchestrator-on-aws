"""Operator client for the GCO vector store (``gco vector``).

:class:`VectorStoreClient` is the CLI-side runtime for the
``{project}-vector-store`` DynamoDB global table provisioned by
``gco/stacks/global_stack.py`` when ``vector_store.enabled`` is set: an
S3-ingested, embedded document corpus searchable by similarity through
the ``corpus-embedding-index`` vector index, replicated to every
deployment region.

Three operations:

* :meth:`VectorStoreClient.ingest` — upload documents to the
  cluster-shared bucket's corpus prefix; the S3-triggered
  ``lambda/vector-ingest`` handler chunks, embeds, and writes them.
  Optionally wait until every uploaded document is searchable.
* :meth:`VectorStoreClient.search` — embed a query with the corpus's own
  model and ``SearchVectors`` the index, optionally against a specific
  replica region and/or filtered to one source document.
* :meth:`VectorStoreClient.status` — table/replica/index state plus the
  resolved names, for "is it ready yet?" (the index takes several
  minutes to reach ACTIVE after first deploy).

Resolution conventions, copied from their precedents:

* **Project** is the ``project_name`` argument (``gco vector`` passes the
  CLI configuration's: cdk.json ``project_name``, the config file,
  ``GCO_PROJECT_NAME``), else ``GCO_PROJECT_NAME``, else ``gco``.
* **Region** of the SSM names and of the DynamoDB data client follows the
  store convention documented in ``gco/services/template_store.py``, with
  the deployment's global Region ahead of ``AWS_REGION``:
  ``DYNAMODB_REGION`` → ``GLOBAL_REGION`` → the ``global_region``
  argument (``gco vector`` passes the configuration's: cdk.json
  ``deployment_regions.global``, the config file, ``GCO_GLOBAL_REGION``)
  → ``AWS_REGION``, else the SDK default chain. The global stack
  publishes the parameters in the global Region only. A ``query_region``
  override retargets ONLY the DynamoDB data client — that is how ``gco
  vector search --region`` reads a specific replica — while SSM discovery
  stays in the global Region and embedding stays on the environment
  chain (``DYNAMODB_REGION`` → ``GLOBAL_REGION`` → ``AWS_REGION``; the
  query vector can be produced anywhere).
* **Names** resolve lazily from SSM (``/{project}/vector-store-table-name``,
  ``/{project}/vector-store-index-name``, and the cluster-shared bucket
  metadata under ``/{project}/cluster-shared-bucket/``) on first use and
  are cached on the instance, the same shape as
  ``gco_mcp.mission.memory.MissionMemoryStore``.
* **Settings** resolve the same way from the parameters the global stack
  publishes next to the names, with the values of the ``vector_store``
  block it was deployed with: ``/{project}/vector-store-corpus-prefix``
  (where :meth:`VectorStoreClient.ingest` uploads: the prefix the ingest
  Lambda watches), and ``/{project}/vector-store-embedding-model-id`` and
  ``/{project}/vector-store-dimensions`` (the model and width
  :meth:`VectorStoreClient.search` embeds the query with: those of the
  corpus and its index). Each is read by the first operation that needs
  it, after the table name, so a deployment without the feature fails on
  the name first. A global stack deployed by an earlier release publishes
  none of them, and a caller may not be allowed to read them (an IAM
  policy written for an earlier release grants ``ssm:GetParameter`` on the
  names only): either reads as the default below, with one warning that
  names the parameter. The names are required; the settings are not.

Request-shape gotchas, live-verified in the Phase 2 spike:
``SearchVectors``' ``SearchVector`` parameter is a plain list of
``{"N": "..."}`` attribute values (the ``{"L": ...}`` wrapper is a
write-side shape), and the response carries hits under ``SearchResults``
as ``{"Item": ..., "Score": float}`` — a lower COSINE score is closer.

Failure contract: infrastructure that is absent or not yet queryable —
table/index missing, the index still building after first deploy
(``SearchVectors`` answers ValidationException for several minutes), SSM
parameters never published because the feature is disabled, missing
credentials, unreachable endpoint — raises
:class:`VectorStoreUnavailableError`; everything else raises
:class:`VectorStoreError`. The CLI surfaces both messages.

The defaults below mirror the ``vector_store`` block of the shipped
``cdk.json`` (``tests/test_vector_cli.py`` asserts the two agree). They
apply only when the deployment's own values cannot be read, as above.
``dimensions`` is a one-way door: immutable after index creation, and
query vectors must come from the same model at the same width or
similarity scores are meaningless.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
import tomllib
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_CORPUS_PREFIX",
    "DEFAULT_DIMENSIONS",
    "DEFAULT_EMBEDDING_MODEL_ID",
    "DEFAULT_TOP_K",
    "VectorStoreClient",
    "VectorStoreError",
    "VectorStoreUnavailableError",
]

#: Defaults mirroring the ``vector_store`` block in ``cdk.json``, used when the
#: deployment's values cannot be read (see the module docstring).
DEFAULT_DIMENSIONS = 1024
DEFAULT_EMBEDDING_MODEL_ID = "amazon.titan-embed-text-v2:0"
DEFAULT_CORPUS_PREFIX = "vector-corpus/"
DEFAULT_TOP_K = 5

#: Model-id substrings whose Titan request body accepts the V2-only
#: ``dimensions`` key — the identical contract the ingest Lambda applies
#: (``lambda/vector-ingest/handler.py``), pinned against it by
#: ``tests/test_vector_cli.py`` so query and corpus vectors can never
#: diverge in request shape.
DIMENSIONS_CAPABLE_MODEL_MARKERS = ("titan-embed-text-v2",)

_TABLE_NAME_PARAM_SUFFIX = "vector-store-table-name"
_INDEX_NAME_PARAM_SUFFIX = "vector-store-index-name"
_BUCKET_NAME_PARAM_SUFFIX = "cluster-shared-bucket/name"
_BUCKET_REGION_PARAM_SUFFIX = "cluster-shared-bucket/region"
_CORPUS_PREFIX_PARAM_SUFFIX = "vector-store-corpus-prefix"
_EMBEDDING_MODEL_ID_PARAM_SUFFIX = "vector-store-embedding-model-id"
_DIMENSIONS_PARAM_SUFFIX = "vector-store-dimensions"

#: The codes SSM answers ``GetParameter`` with when the caller is not allowed
#: to read the parameter, as in ``gco_mcp/mission/memory.py``: a settings
#: parameter the caller may not read reads as the default.
_NOT_ALLOWED_ERROR_CODES = frozenset({"AccessDeniedException", "NotAuthorized"})

#: Suffixes the ingest pipeline understands; everything else is skipped
#: server-side, so refusing the upload client-side is kinder.
_INGESTIBLE_SUFFIXES = (".txt", ".md", ".jsonl")

#: The ingest Lambda's limits (``MAX_OBJECT_BYTES``, ``MAX_CHUNKS_PER_OBJECT``
#: and ``MAX_CHUNK_CHARS`` in lambda/vector-ingest/handler.py, which this CLI
#: does not ship with; tests/test_vector_cli.py holds the two to each other).
_INGEST_MAX_OBJECT_BYTES = 4 * 1024 * 1024
_INGEST_MAX_CHUNKS = 500
_INGEST_MAX_CHUNK_CHARS = 2000

_UNAVAILABLE_HINT = (
    "the vector store is unavailable — the table or index may not be "
    "provisioned (deploy with vector_store.enabled: true), or the vector "
    "index may still be building after the first deploy (several minutes)"
)

#: Region variables read first, the convention shared with the sibling
#: DynamoDB stores. The deployment's global Region comes after them, then
#: ``AWS_REGION`` (see :func:`_resolve_region`).
_REGION_ENV_ORDER = ("DYNAMODB_REGION", "GLOBAL_REGION")


class VectorStoreError(RuntimeError):
    """A vector-store operation failed."""


class VectorStoreUnavailableError(VectorStoreError):
    """The vector-store infrastructure is absent or not yet queryable.

    Raised for the degradable cases: table/index not provisioned, SSM
    name parameters never published, the vector index still building
    after creation, missing credentials, or an unreachable endpoint —
    so an operator can tell "no matches" from "not there".
    """


def _resolve_region(global_region: str | None = None) -> str | None:
    """Return the Region to use, or ``None`` for the SDK's default chain.

    ``DYNAMODB_REGION``, then ``GLOBAL_REGION``, then ``global_region``
    (the deployment's global Region, when the caller knows it), then
    ``AWS_REGION``. The global Region used to be missing from the chain,
    so an operator whose ``AWS_REGION`` or profile Region was not the
    global one could not reach the store.
    """
    for env_var in _REGION_ENV_ORDER:
        value = os.environ.get(env_var)
        if value:
            return value
    return global_region or os.environ.get("AWS_REGION") or None


def _number_attr(value: float) -> dict[str, str]:
    """Render one vector component as a DynamoDB number attribute value."""
    return {"N": repr(float(value))}


def _plain(value: Any) -> Any:
    """Collapse ``TypeDeserializer`` output into JSON-friendly primitives."""
    from decimal import Decimal

    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, list):
        return [_plain(entry) for entry in value]
    if isinstance(value, dict):
        return {key: _plain(entry) for key, entry in value.items()}
    return value


def _embedding_request_body(text: str, model_id: str, dimensions: int) -> str:
    """Build the Titan-contract request body for one query.

    Byte-identical to the ingest Lambda's builder: the ``dimensions``
    key rides only for model families known to accept it, so a V1-style
    corpus keeps working and a V2 corpus always pins the width.
    """
    body: dict[str, Any] = {"inputText": text}
    if any(marker in model_id for marker in DIMENSIONS_CAPABLE_MODEL_MARKERS):
        body["dimensions"] = dimensions
    return json.dumps(body)


def _text_chunk_count(text: str) -> int:
    """How many chunks the ingest Lambda's ``chunk_text`` makes of a .txt/.md *text*.

    The same greedy packing: blank-line separated paragraphs, joined by a
    blank line up to ``_INGEST_MAX_CHUNK_CHARS``, a longer paragraph split at
    exactly that width.
    """
    count = 0
    current = 0  # length of the chunk being packed; 0 when there is none
    paragraphs = (part.strip() for part in text.replace("\r\n", "\n").split("\n\n"))
    for paragraph in paragraphs:
        for start in range(0, len(paragraph), _INGEST_MAX_CHUNK_CHARS):
            piece = len(paragraph[start : start + _INGEST_MAX_CHUNK_CHARS])
            if not current:
                current = piece
            elif current + 2 + piece <= _INGEST_MAX_CHUNK_CHARS:
                current += 2 + piece
            else:
                count += 1
                current = piece
    return count + (1 if current else 0)


def _check_ingest_limits(path: Path) -> None:
    """Refuse a file the ingest Lambda would refuse as too large, before any upload.

    The Lambda fails an object over ``_INGEST_MAX_OBJECT_BYTES`` or with more
    than ``_INGEST_MAX_CHUNKS`` chunks (one per non-empty .jsonl line) without
    writing a chunk, so ``--wait`` could only time out on it.
    """
    size = path.stat().st_size
    if size > _INGEST_MAX_OBJECT_BYTES:
        raise VectorStoreError(
            f"{path.name}: {size} bytes, over the {_INGEST_MAX_OBJECT_BYTES}-byte limit "
            "of the ingest Lambda; split it into smaller files"
        )
    text = path.read_bytes().decode("utf-8", errors="replace")
    if path.suffix.lower() == ".jsonl":
        chunks = sum(1 for line in text.splitlines() if line.strip())
    else:
        chunks = _text_chunk_count(text)
    if chunks > _INGEST_MAX_CHUNKS:
        raise VectorStoreError(
            f"{path.name}: {chunks} chunks, over the {_INGEST_MAX_CHUNKS}-chunk limit "
            "of the ingest Lambda; split it into smaller files"
        )


class VectorStoreClient:
    """Operator client for ingest, search, and status.

    Constructor arguments exist for tests and for callers that already
    know the deployed names; with no arguments every name resolves
    lazily from SSM on first use, so constructing a client on a host
    without AWS credentials is free.

    Args:
        table_name: Table name override; ``None`` resolves from SSM.
        index_name: Index name override; ``None`` resolves from SSM.
        bucket_name: Corpus bucket override; ``None`` resolves from SSM.
        project_name: Project whose ``/{project}/...`` SSM names to read
            (``gco vector`` passes its configuration's). ``None`` reads
            ``GCO_PROJECT_NAME``, else ``gco``.
        global_region: The deployment's global Region, where the SSM
            names and the table the data client reads by default live
            (``gco vector`` passes its configuration's).
            ``DYNAMODB_REGION`` and ``GLOBAL_REGION`` still come first;
            ``None`` falls back to ``AWS_REGION``, then the SDK default.
        query_region: Region whose replica the DynamoDB data client
            reads (``gco vector search --region``). ``None`` follows the
            chain above. SSM and embedding never follow this override.
        embedding_model_id: Embedding model override. ``None`` resolves
            the deployed ``vector_store.embedding_model_id`` from SSM on
            the first embedding (:data:`DEFAULT_EMBEDDING_MODEL_ID` when
            the global stack publishes none or the caller may not read
            it). Must match the model the corpus was ingested with.
        dimensions: Embedding width override. ``None`` resolves the
            deployed ``vector_store.dimensions`` the same way
            (:data:`DEFAULT_DIMENSIONS` as the fallback). Must match the
            deployed index width (one-way door).
        corpus_prefix: Upload prefix override. ``None`` resolves the
            deployed ``vector_store.corpus_prefix``, the S3 key prefix the
            ingest Lambda watches, on the first ingest
            (:data:`DEFAULT_CORPUS_PREFIX` as the fallback).
    """

    def __init__(
        self,
        table_name: str | None = None,
        index_name: str | None = None,
        *,
        bucket_name: str | None = None,
        project_name: str | None = None,
        global_region: str | None = None,
        query_region: str | None = None,
        embedding_model_id: str | None = None,
        dimensions: int | None = None,
        corpus_prefix: str | None = None,
    ) -> None:
        self._table_name = table_name
        self._index_name = index_name
        self._bucket_name = bucket_name
        self._bucket_region: str | None = None
        self._project_name = project_name
        self._global_region = global_region
        self._query_region = query_region
        self._embedding_model_id = embedding_model_id
        self._dimensions = None if dimensions is None else int(dimensions)
        self._corpus_prefix = corpus_prefix
        self._dynamodb_client: Any = None
        self._bedrock_client: Any = None
        self._s3_client: Any = None

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #

    def _home_region(self) -> str | None:
        """Return the Region of the SSM names and of the default data client."""
        return _resolve_region(self._global_region)

    def _parameter_name(self, suffix: str) -> str:
        """Return ``/{project}/{suffix}``, the SSM name the global stack publishes."""
        project_name = self._project_name or os.environ.get("GCO_PROJECT_NAME") or "gco"
        return f"/{project_name}/{suffix}"

    def _resolve_ssm_name(self, suffix: str) -> str:
        """Fetch ``/{project}/{suffix}`` from SSM, mapping absence to unavailable."""
        from botocore.exceptions import BotoCoreError, ClientError

        from gco.services.aws_ssm import get_ssm_parameter

        param_name = self._parameter_name(suffix)
        try:
            return get_ssm_parameter(param_name, region=self._home_region())
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code")
            if code == "ParameterNotFound":
                raise VectorStoreUnavailableError(
                    f"SSM parameter {param_name} not found — {_UNAVAILABLE_HINT}"
                ) from err
            raise VectorStoreError(f"SSM lookup for {param_name} failed: {err}") from err
        except BotoCoreError as err:
            raise VectorStoreUnavailableError(
                f"SSM unreachable resolving {param_name} — {_UNAVAILABLE_HINT}"
            ) from err

    def _resolve_ssm_setting(self, suffix: str, key: str, default: str) -> str:
        """Return the deployed ``vector_store.<key>`` at ``/{project}/{suffix}``, or ``default``.

        A parameter that does not exist reads as ``default``, with a warning:
        a global stack deployed by an earlier release publishes no settings,
        and its ingest Lambda may still use another value. So does one the
        caller is not allowed to read (:data:`_NOT_ALLOWED_ERROR_CODES`): an
        IAM policy written for an earlier release grants ``ssm:GetParameter``
        on the names only. The caller caches the result, so a client warns
        once per setting. Other SSM failures map as in
        :meth:`_resolve_ssm_name`.
        """
        from botocore.exceptions import BotoCoreError, ClientError

        from gco.services.aws_ssm import get_ssm_parameter

        param_name = self._parameter_name(suffix)
        try:
            return get_ssm_parameter(param_name, region=self._home_region())
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code")
            if code == "ParameterNotFound":
                logger.warning(
                    "SSM parameter %s not found (a global stack deployed by an earlier "
                    "release does not publish it); using the default vector_store.%s, %r. "
                    "Deploy the global stack for a different value to take effect.",
                    param_name,
                    key,
                    default,
                )
                return default
            if code in _NOT_ALLOWED_ERROR_CODES:
                logger.warning(
                    "Not allowed to read SSM parameter %s (%s); using the default "
                    "vector_store.%s, %r. Allow ssm:GetParameter on it for the deployed "
                    "value to take effect.",
                    param_name,
                    code,
                    key,
                    default,
                )
                return default
            raise VectorStoreError(f"SSM lookup for {param_name} failed: {err}") from err
        except BotoCoreError as err:
            raise VectorStoreUnavailableError(
                f"SSM unreachable resolving {param_name} — {_UNAVAILABLE_HINT}"
            ) from err

    def _resolve_corpus_prefix(self) -> str:
        """Return the cached upload prefix, fetching ``vector_store.corpus_prefix`` on first call."""
        if self._corpus_prefix is None:
            self._corpus_prefix = self._resolve_ssm_setting(
                _CORPUS_PREFIX_PARAM_SUFFIX, "corpus_prefix", DEFAULT_CORPUS_PREFIX
            )
        return self._corpus_prefix

    def _resolve_embedding_model_id(self) -> str:
        """Return the cached query model, fetching ``vector_store.embedding_model_id`` on first call."""
        if self._embedding_model_id is None:
            self._embedding_model_id = self._resolve_ssm_setting(
                _EMBEDDING_MODEL_ID_PARAM_SUFFIX, "embedding_model_id", DEFAULT_EMBEDDING_MODEL_ID
            )
        return self._embedding_model_id

    def _resolve_dimensions(self) -> int:
        """Return the cached query width, fetching ``vector_store.dimensions`` on first call.

        A published value that is not a positive integer raises
        :class:`VectorStoreError`.
        """
        if self._dimensions is None:
            raw = self._resolve_ssm_setting(
                _DIMENSIONS_PARAM_SUFFIX, "dimensions", str(DEFAULT_DIMENSIONS)
            )
            try:
                value = int(raw)
            except ValueError:
                value = 0
            if value < 1:
                raise VectorStoreError(
                    f"SSM parameter {self._parameter_name(_DIMENSIONS_PARAM_SUFFIX)} holds "
                    f"{raw!r}, not a positive integer"
                )
            self._dimensions = value
        return self._dimensions

    def _resolve_table_name(self) -> str:
        if self._table_name is None:
            self._table_name = self._resolve_ssm_name(_TABLE_NAME_PARAM_SUFFIX)
        return self._table_name

    def _resolve_index_name(self) -> str:
        if self._index_name is None:
            self._index_name = self._resolve_ssm_name(_INDEX_NAME_PARAM_SUFFIX)
        return self._index_name

    def _resolve_bucket(self) -> tuple[str, str | None]:
        """Return ``(bucket_name, bucket_region)`` for corpus uploads."""
        if self._bucket_name is None:
            self._bucket_name = self._resolve_ssm_name(_BUCKET_NAME_PARAM_SUFFIX)
            self._bucket_region = self._resolve_ssm_name(_BUCKET_REGION_PARAM_SUFFIX)
        return self._bucket_name, self._bucket_region

    def _get_dynamodb_client(self) -> Any:
        if self._dynamodb_client is None:
            import boto3

            self._dynamodb_client = boto3.client(
                "dynamodb", region_name=self._query_region or self._home_region()
            )
        return self._dynamodb_client

    def _get_bedrock_client(self) -> Any:
        if self._bedrock_client is None:
            import boto3

            self._bedrock_client = boto3.client("bedrock-runtime", region_name=_resolve_region())
        return self._bedrock_client

    def _get_s3_client(self, bucket_region: str | None) -> Any:
        if self._s3_client is None:
            import boto3

            self._s3_client = boto3.client("s3", region_name=bucket_region or _resolve_region())
        return self._s3_client

    def _embed(self, text: str) -> list[float]:
        """Embed ``text`` with the corpus's model at the index width, guarding the one-way door."""
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            NoCredentialsError,
            PartialCredentialsError,
        )

        if not text.strip():
            raise VectorStoreError("query text must be non-empty")

        # The corpus's own model and width, as the global stack publishes them.
        model_id = self._resolve_embedding_model_id()
        dimensions = self._resolve_dimensions()
        try:
            response = self._get_bedrock_client().invoke_model(
                modelId=model_id,
                body=_embedding_request_body(text, model_id, dimensions),
                contentType="application/json",
                accept="application/json",
            )
        except (NoCredentialsError, PartialCredentialsError) as err:
            raise VectorStoreUnavailableError(f"no AWS credentials — {_UNAVAILABLE_HINT}") from err
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code") or "ClientError"
            raise VectorStoreError(f"query embedding failed (bedrock {code}): {err}") from err
        except BotoCoreError as err:
            raise VectorStoreUnavailableError(f"Bedrock unreachable — {_UNAVAILABLE_HINT}") from err

        payload = json.loads(response["body"].read())
        vector = payload.get("embedding") if isinstance(payload, dict) else None
        if not isinstance(vector, list) or not vector:
            raise VectorStoreError(f"embedding response from {model_id!r} carried no vector")
        if len(vector) != dimensions:
            raise VectorStoreError(
                f"embedding width {len(vector)} does not match the configured index "
                f"width {dimensions}; the model {model_id!r} "
                "ignored the requested dimensions — align vector_store.dimensions "
                "with the model's output width (both are one-way doors on the "
                "deployed index)"
            )
        return [float(value) for value in vector]

    # ------------------------------------------------------------------ #
    # operations
    # ------------------------------------------------------------------ #

    def search(
        self,
        query: str,
        top_k: int = DEFAULT_TOP_K,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the corpus chunks most similar to ``query``.

        Args:
            query: Query text; embedded with the same model and width
                the index was built for.
            top_k: Number of results to request, from 1 to
                :data:`gco.vector_search.SEARCH_VECTORS_MAX_TOP_K`.
            source: When set, an inline equality filter on the chunk's
                ``source`` (the full S3 object key) — the one attribute
                the index declares as an ``INLINE_FILTER``.

        Returns:
            A list of plain dicts — the index's ``INCLUDE`` projection
            (``text``, ``source``, ``chunk_index``, ``title``,
            ``embedding_model_id``) plus ``doc_id`` and a float
            ``score`` (lower is closer under COSINE).

        Raises:
            VectorStoreUnavailableError: Table/index absent, index still
                building, no credentials, or endpoint unreachable.
            VectorStoreError: ``top_k`` outside 1 to
                :data:`gco.vector_search.SEARCH_VECTORS_MAX_TOP_K`, before any
                call, or any other failure.
        """
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            NoCredentialsError,
            PartialCredentialsError,
        )

        from gco.vector_search import SEARCH_VECTORS_MAX_TOP_K

        # SearchVectors rejects a larger TopK with the ValidationException a
        # building index answers, which would read as "unavailable" below.
        if not 1 <= int(top_k) <= SEARCH_VECTORS_MAX_TOP_K:
            raise VectorStoreError(
                f"top_k must be from 1 to {SEARCH_VECTORS_MAX_TOP_K}, got {top_k!r}: DynamoDB's "
                f"SearchVectors returns at most {SEARCH_VECTORS_MAX_TOP_K} results per request"
            )

        # Resolve names before embedding: a deployment without the feature
        # fails fast on the SSM lookup instead of paying a Bedrock call.
        table_name = self._resolve_table_name()
        index_name = self._resolve_index_name()
        vector = self._embed(query)

        request: dict[str, Any] = {
            "TableName": table_name,
            "IndexName": index_name,
            "SearchVector": [_number_attr(value) for value in vector],
            "TopK": int(top_k),
        }
        if source is not None:
            # ``source`` is a DynamoDB reserved keyword (live-verified: the
            # bare name is a ValidationException), so it rides behind an
            # ExpressionAttributeNames alias — same as the ingest-wait Scan.
            request["SearchConditionExpression"] = "#source = :source"
            request["ExpressionAttributeNames"] = {"#source": "source"}
            request["ExpressionAttributeValues"] = {":source": {"S": str(source)}}

        try:
            response = self._get_dynamodb_client().search_vectors(**request)
        except (NoCredentialsError, PartialCredentialsError) as err:
            raise VectorStoreUnavailableError(f"no AWS credentials — {_UNAVAILABLE_HINT}") from err
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code")
            if code in ("ResourceNotFoundException", "ValidationException"):
                # ValidationException is what SearchVectors answers while
                # the index is still building after creation.
                raise VectorStoreUnavailableError(
                    f"SearchVectors failed ({code}) — {_UNAVAILABLE_HINT}: {err}"
                ) from err
            raise VectorStoreError(f"vector-store search failed: {err}") from err
        except BotoCoreError as err:
            raise VectorStoreUnavailableError(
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
            # recreated index with a different projection must not flood
            # terminal output with a thousand floats.
            item.pop("embedding", None)
            score = entry.get("Score")
            if score is not None:
                item["score"] = float(score)
            results.append(item)
        return results

    def status(self) -> dict[str, Any]:
        """Return table, replica, and index state for the store.

        The index takes several minutes to reach ACTIVE after the first
        deploy (queries answer ValidationException until then), so this
        is the "is it ready yet?" surface.

        Raises:
            VectorStoreUnavailableError: SSM names absent (feature not
                provisioned), the table missing, no credentials, or the
                endpoint unreachable.
            VectorStoreError: Any other failure.
        """
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            NoCredentialsError,
            PartialCredentialsError,
        )

        table_name = self._resolve_table_name()
        index_name = self._resolve_index_name()
        try:
            table = self._get_dynamodb_client().describe_table(TableName=table_name)["Table"]
        except (NoCredentialsError, PartialCredentialsError) as err:
            raise VectorStoreUnavailableError(f"no AWS credentials — {_UNAVAILABLE_HINT}") from err
        except ClientError as err:
            code = err.response.get("Error", {}).get("Code")
            if code == "ResourceNotFoundException":
                raise VectorStoreUnavailableError(
                    f"table {table_name} not found in this region — {_UNAVAILABLE_HINT}"
                ) from err
            raise VectorStoreError(f"DescribeTable failed: {err}") from err
        except BotoCoreError as err:
            raise VectorStoreUnavailableError(
                f"DynamoDB unreachable — {_UNAVAILABLE_HINT}"
            ) from err

        # Vector indexes surface under a dedicated describe key; read it
        # defensively (any key naming "Vector") the way the Phase 2 spike
        # did, so a rename in the evolving API degrades to NOT_VISIBLE
        # instead of a KeyError.
        index_status = "NOT_VISIBLE"
        for key, value in table.items():
            if "Vector" in key and isinstance(value, list):
                for index in value:
                    if isinstance(index, dict) and index.get("IndexName") == index_name:
                        index_status = str(index.get("IndexStatus", "UNKNOWN"))
        return {
            "table_name": table_name,
            "index_name": index_name,
            "region": self._query_region or self._home_region() or "sdk-default",
            "table_status": table.get("TableStatus"),
            "item_count": int(table.get("ItemCount", 0)),
            "index_status": index_status,
            "replicas": [
                {
                    "region": replica.get("RegionName"),
                    "status": replica.get("ReplicaStatus"),
                }
                for replica in table.get("Replicas", [])
            ],
        }

    def ingest(
        self,
        paths: list[Path],
        *,
        wait_timeout_seconds: int = 0,
    ) -> dict[str, Any]:
        """Upload documents to the corpus prefix and optionally wait.

        Uploading IS ingestion: the S3 notification invokes the ingest
        Lambda, which chunks, embeds, and writes the items. With
        ``wait_timeout_seconds`` > 0, polls the table until every
        uploaded document has at least one chunk item (matching on the
        chunk's ``source`` key) or the timeout elapses.

        Args:
            paths: Files to upload. Every path must exist and carry an
                ingestible suffix (.txt, .md, .jsonl). Each uploads to the
                corpus prefix (the deployed ``vector_store.corpus_prefix``)
                plus its file name (the directory is not part of the key),
                so the file names must be distinct; a name already in the
                corpus replaces that document.
            wait_timeout_seconds: 0 returns right after the uploads.

        Returns:
            A summary dict: the bucket, per-file uploaded keys, and —
            when waiting — per-source chunk counts and whether the wait
            timed out.

        Raises:
            VectorStoreUnavailableError: The table name or bucket SSM
                parameters absent (no vector store is deployed, so nothing
                would read the files: none is uploaded), no credentials, or
                endpoint unreachable.
            VectorStoreError: A path is missing or not ingestible, two
                paths share a file name, or the upload fails.
        """
        from botocore.exceptions import BotoCoreError, ClientError

        if not paths:
            raise VectorStoreError("nothing to ingest: no files given")
        for path in paths:
            if not path.is_file():
                raise VectorStoreError(f"not a file: {path}")
            if path.suffix.lower() not in _INGESTIBLE_SUFFIXES:
                raise VectorStoreError(
                    f"{path.name}: unsupported suffix {path.suffix!r} — the ingest "
                    f"pipeline reads {', '.join(_INGESTIBLE_SUFFIXES)}"
                )
            _check_ingest_limits(path)
        # The key drops the directory: two files with one name would land
        # on one key, and the second upload would replace the first.
        first_by_name: dict[str, Path] = {}
        for path in paths:
            if path.name in first_by_name:
                raise VectorStoreError(
                    f"{first_by_name[path.name]} and {path} would both upload as "
                    f"{path.name} under the corpus prefix: the corpus key is the file "
                    "name, so the second would replace the first. Rename one of them."
                )
            first_by_name[path.name] = path

        # The table name first: without a deployed store nothing watches the
        # prefix, so the files are refused before any upload, and a settings
        # parameter missing below means a global stack that predates it.
        self._resolve_table_name()
        corpus_prefix = self._resolve_corpus_prefix()
        bucket_name, bucket_region = self._resolve_bucket()
        client = self._get_s3_client(bucket_region)
        uploaded: list[str] = []
        for path in paths:
            key = f"{corpus_prefix}{path.name}"
            try:
                client.put_object(Bucket=bucket_name, Key=key, Body=path.read_bytes())
            except (ClientError, BotoCoreError) as err:
                raise VectorStoreError(f"upload of {path.name} failed: {err}") from err
            uploaded.append(key)

        summary: dict[str, Any] = {"bucket": bucket_name, "uploaded": uploaded}
        if wait_timeout_seconds > 0:
            summary.update(self._wait_for_sources(uploaded, wait_timeout_seconds))
        return summary

    def _wait_for_sources(self, keys: list[str], timeout_seconds: int) -> dict[str, Any]:
        """Poll until every source key has at least one chunk item.

        A filtered ``Scan`` per poll is deliberate: there is no
        by-source key schema, corpora are document-scale (not
        row-scale), and this runs only in the interactive --wait path.
        """
        from botocore.exceptions import BotoCoreError, ClientError

        table_name = self._resolve_table_name()
        client = self._get_dynamodb_client()
        deadline = time.monotonic() + timeout_seconds
        counts: dict[str, int] = dict.fromkeys(keys, 0)
        while True:
            for key in keys:
                try:
                    counts[key] = self._count_source_chunks(client, table_name, key)
                except ClientError as err:
                    code = err.response.get("Error", {}).get("Code")
                    if code == "ResourceNotFoundException":
                        raise VectorStoreUnavailableError(
                            f"table {table_name} not found — {_UNAVAILABLE_HINT}"
                        ) from err
                    raise VectorStoreError(f"ingest wait failed: {err}") from err
                except BotoCoreError as err:
                    raise VectorStoreUnavailableError(
                        f"DynamoDB unreachable — {_UNAVAILABLE_HINT}"
                    ) from err
            if all(count > 0 for count in counts.values()):
                return {"chunks_by_source": counts, "timed_out": False}
            if time.monotonic() >= deadline:
                return {"chunks_by_source": counts, "timed_out": True}
            time.sleep(3)

    @staticmethod
    def _count_source_chunks(client: Any, table_name: str, source_key: str) -> int:
        """Count chunk items for one source key with a paginated filtered Scan."""
        count = 0
        start_key: dict[str, Any] | None = None
        while True:
            request: dict[str, Any] = {
                "TableName": table_name,
                "Select": "COUNT",
                "FilterExpression": "#source = :source",
                "ExpressionAttributeNames": {"#source": "source"},
                "ExpressionAttributeValues": {":source": {"S": source_key}},
            }
            if start_key:
                request["ExclusiveStartKey"] = start_key
            response = client.scan(**request)
            count += int(response.get("Count", 0))
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                return count


def _is_gco_checkout_root(root: Path) -> bool:
    """Return whether *root* is the top level of a GCO Git checkout."""
    file_markers = (root / "cdk.json", root / "app.py", root / "pyproject.toml")
    if not (root / ".git").exists() or not all(marker.is_file() for marker in file_markers):
        return False
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    top_level = result.stdout.strip()
    if result.returncode != 0 or not top_level or Path(top_level).resolve() != root:
        return False
    try:
        project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError:
        return False
    project_metadata = project.get("project")
    return isinstance(project_metadata, dict) and project_metadata.get("name") == "gco-cli"


def demo_corpus_paths() -> list[Path]:
    """Return the checkout's ``docs/*.md`` as a self-contained demo corpus.

    ``gco vector ingest --demo`` seeds the store with GCO's own feature
    documentation — always present in a source checkout, meaningful to
    search ("how does capacity history work?"), and free of licensing
    questions. Installed (pip/uvx) distributions do not carry ``docs/``,
    so the demo requires a checkout as the process working directory.
    """
    root = Path.cwd().resolve()
    docs_dir = root / "docs"
    if not _is_gco_checkout_root(root) or not docs_dir.is_dir():
        raise VectorStoreError(
            "the demo corpus is the checkout's docs/*.md — run from a GCO "
            "source checkout, or pass explicit files to ingest instead"
        )
    paths = sorted(docs_dir.glob("*.md"))
    if docs_dir.is_symlink() or any(path.is_symlink() or not path.is_file() for path in paths):
        raise VectorStoreError(
            "the demo corpus must contain only regular docs/*.md files inside the GCO checkout"
        )
    if not paths:
        raise VectorStoreError(f"no *.md files found under {docs_dir}")
    return paths
