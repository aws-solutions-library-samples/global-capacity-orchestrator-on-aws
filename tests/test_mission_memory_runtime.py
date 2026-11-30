"""Unit tests for the mission-memory runtime modules
(`gco_mcp/mission/embeddings.py`, `gco_mcp/mission/memory.py`) with mocked
boto3 — no live AWS. Pins the two request-shape gotchas (`SearchVector` is a
plain list of `{"N": ...}` values, never `L`-wrapped; the written
`directive_embedding` attribute *is* the `L`-wrapped form) and the degradation
taxonomy: absent table/index, backfilling index, missing SSM parameters, and
missing credentials all raise `MissionMemoryUnavailableError`, while write-path
`ValidationException` stays a hard `MissionMemoryError`. Also covers the
Bedrock FTU escalation, malformed-embedding responses, SSM-lazy name caching,
the `mission_memory.top_k` / `retention_days` settings the global stack
publishes (each read once on first need, an explicit count winning, 3 and 365
when a parameter is missing or the caller may not read it, a malformed value a
hard error), search counts held to 1-100, the most results one `SearchVectors`
request returns (a count a caller passes is refused before any call, a
published `top_k` above 100 like a malformed value), the
`DYNAMODB_REGION` → `GLOBAL_REGION` → `AWS_REGION` resolution order, the
runtime defaults agreeing with the config loader's, and a skip-marked Floci
placeholder (the emulator does not implement `SearchVectors`).

Covers ``gco_mcp/mission/embeddings.py`` and ``gco_mcp/mission/memory.py``
with mocked boto3 — no live AWS. The two request-shape gotchas from the
design get explicit assertions: ``SearchVector`` must be a *plain list*
of ``{"N": ...}`` attribute values (never wrapped in ``{"L": ...}``),
while the written ``directive_embedding`` item attribute *is* the
``L``-wrapped form. Error-taxonomy tests pin the degradation contract:
absent tables, a backfilling index, missing SSM parameters, and missing
credentials all surface as ``MissionMemoryUnavailableError`` so the
engine can treat them as "no prior context" and the CLI can explain
them, while genuine request bugs stay ``MissionMemoryError``.

A skip-marked Floci placeholder records that the emulator does not
implement ``SearchVectors``, following the DynamoDB-backend precedent
in ``tests/test_mission_state.py``.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from botocore.exceptions import ConnectionError as BotocoreConnectionError
from botocore.exceptions import NoCredentialsError

from gco.bedrock import (
    MISSION_MEMORY_EMBEDDING_DIMENSIONS,
    BedrockFTUFormNotAcceptedError,
    get_default_embedding_model_id,
)
from gco.config.config_loader import ConfigLoader
from gco.vector_search import SEARCH_VECTORS_MAX_TOP_K
from gco_mcp.mission import embeddings as embeddings_module
from gco_mcp.mission import memory as memory_module
from gco_mcp.mission.embeddings import EmbeddingError, embed_text
from gco_mcp.mission.memory import (
    DEFAULT_RETENTION_DAYS,
    DEFAULT_TOP_K,
    MEMORY_SCHEMA_VERSION,
    MissionMemoryError,
    MissionMemoryStore,
    MissionMemoryUnavailableError,
)
from tests._aws import client_error

# ---------------------------------------------------------------------------
# Fakes and helpers
# ---------------------------------------------------------------------------


class _FakeBody:
    """Duck-type of the ``StreamingBody`` in an ``invoke_model`` response."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def read(self) -> bytes:
        return self._raw


class _FakeBedrockClient:
    """Records ``invoke_model`` calls; returns a canned payload or raises."""

    def __init__(self, payload: Any = None, raises: Exception | None = None) -> None:
        self._payload = payload
        self._raises = raises
        self.invoke_calls: list[dict[str, Any]] = []

    def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
        self.invoke_calls.append(kwargs)
        if self._raises is not None:
            raise self._raises
        raw = (
            self._payload
            if isinstance(self._payload, bytes)
            else json.dumps(self._payload).encode()
        )
        return {"body": _FakeBody(raw)}


def _patch_boto3_session(client: Any) -> mock._patch:
    """Patch the lazy ``boto3`` import in ``embeddings._build_client``.

    Same pattern as ``tests/test_mission_sampling.py``: the module
    imports ``boto3`` *inside* the function, so a fake module is
    injected through ``sys.modules``.
    """
    fake_session = mock.MagicMock()
    fake_session.client.return_value = client
    fake_boto3 = mock.MagicMock()
    fake_boto3.Session.return_value = fake_session
    return mock.patch.dict("sys.modules", {"boto3": fake_boto3})


class _FakeDynamoClient:
    """Records ``put_item`` / ``search_vectors`` / ``scan`` calls; replays or raises."""

    def __init__(
        self,
        search_response: dict[str, Any] | None = None,
        put_raises: Exception | None = None,
        search_raises: Exception | None = None,
        scan_responses: list[dict[str, Any]] | None = None,
        scan_raises: Exception | None = None,
    ) -> None:
        self._search_response = search_response or {"SearchResults": []}
        self._put_raises = put_raises
        self._search_raises = search_raises
        self._scan_responses = list(scan_responses or [{"Items": []}])
        self._scan_raises = scan_raises
        self.put_calls: list[dict[str, Any]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.scan_calls: list[dict[str, Any]] = []

    def put_item(self, **kwargs: Any) -> dict[str, Any]:
        self.put_calls.append(kwargs)
        if self._put_raises is not None:
            raise self._put_raises
        return {}

    def search_vectors(self, **kwargs: Any) -> dict[str, Any]:
        self.search_calls.append(kwargs)
        if self._search_raises is not None:
            raise self._search_raises
        return self._search_response

    def scan(self, **kwargs: Any) -> dict[str, Any]:
        self.scan_calls.append(kwargs)
        if self._scan_raises is not None:
            raise self._scan_raises
        return self._scan_responses[min(len(self.scan_calls) - 1, len(self._scan_responses) - 1)]


def _fake_ssm(
    monkeypatch: pytest.MonkeyPatch, values: Mapping[str, str] | None = None
) -> list[str]:
    """Answer the store's SSM reads from ``values``, keyed by parameter suffix.

    Any other parameter is ``ParameterNotFound``, as on a global stack
    deployed before it published the ``mission_memory`` settings. Returns the
    names read, in order.
    """
    served = dict(values or {})
    reads: list[str] = []

    def _get(name: str, **kwargs: Any) -> str:
        reads.append(name)
        suffix = name.rsplit("/", 1)[-1]
        if suffix in served:
            return served[suffix]
        raise client_error("ParameterNotFound", operation="GetParameter")

    monkeypatch.setattr("gco.services.aws_ssm.get_ssm_parameter", _get)
    return reads


def _make_store(
    client: _FakeDynamoClient,
    monkeypatch: pytest.MonkeyPatch,
    vector: list[float] | None = None,
    **kwargs: Any,
) -> MissionMemoryStore:
    """A store with injected names, a fake client, and a stubbed embedder.

    Its SSM publishes no settings (see :func:`_fake_ssm`), so searches and
    writes use the defaults unless a test serves values or passes them.
    """
    resolved_vector = vector if vector is not None else [0.1, -0.2, 0.3]
    kwargs.setdefault("dimensions", len(resolved_vector))
    kwargs.setdefault("embedding_model_id", "unit-test-embed-model")
    store = MissionMemoryStore("memory-table", "memory-index", **kwargs)
    store._client = client
    monkeypatch.setattr(memory_module, "embed_text", lambda text, **_: list(resolved_vector))
    _fake_ssm(monkeypatch)
    return store


def _session(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "session_id": "mission-0001",
        "directive_text": "Reduce validation loss below 0.5 on the demo model",
        "criteria": [
            {"criterion_id": "loss-under-half", "kind": "metric_threshold"},
            {"criterion_id": "loss-stable", "kind": "predicate"},
        ],
        "tool_allowlist": ["find_examples", "find_docs"],
        "created_at": "2026-08-10T12:00:00+00:00",
        "ended_at": "2026-08-10T12:34:56+00:00",
        "iterations": [{}, {}, {}],
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# embeddings.embed_text
# ---------------------------------------------------------------------------


class TestEmbedText:
    def test_happy_path_request_and_response_shape(self) -> None:
        client = _FakeBedrockClient(payload={"embedding": [0.25, -1, 2]})
        with _patch_boto3_session(client):
            vector = embed_text("hello", model_id="explicit-model", dimensions=512)

        assert vector == [0.25, -1.0, 2.0]
        assert all(isinstance(v, float) for v in vector)
        (call,) = client.invoke_calls
        assert call["modelId"] == "explicit-model"
        assert call["contentType"] == "application/json"
        assert call["accept"] == "application/json"
        assert json.loads(call["body"]) == {"inputText": "hello", "dimensions": 512}

    def test_omits_dimensions_when_none(self) -> None:
        client = _FakeBedrockClient(payload={"embedding": [0.5]})
        with _patch_boto3_session(client):
            embed_text("hello", model_id="explicit-model")

        (call,) = client.invoke_calls
        assert json.loads(call["body"]) == {"inputText": "hello"}

    def test_resolves_default_model_id_from_canonical_config(self) -> None:
        # No model_id argument: the checked-in default must flow through —
        # the same accessor the deployed index's documentation points at.
        client = _FakeBedrockClient(payload={"embedding": [0.5]})
        with _patch_boto3_session(client):
            embed_text("hello")

        (call,) = client.invoke_calls
        assert call["modelId"] == get_default_embedding_model_id()

    @pytest.mark.parametrize("text", ["", "   ", "\n\t"])
    def test_empty_text_raises_before_any_client_work(self, text: str) -> None:
        # No boto3 patch: reaching the client would ImportError-free but
        # build a real session; failing first proves the validation order.
        with (
            mock.patch.object(
                embeddings_module, "_build_client", side_effect=AssertionError("client built")
            ),
            pytest.raises(EmbeddingError, match="embedding_empty_text"),
        ):
            embed_text(text, model_id="explicit-model")

    def test_client_error_maps_to_coded_embedding_error(self) -> None:
        client = _FakeBedrockClient(
            raises=client_error("ThrottlingException", operation="InvokeModel")
        )
        with (
            _patch_boto3_session(client),
            pytest.raises(EmbeddingError, match="embedding_bedrock_ThrottlingException"),
        ):
            embed_text("hello", model_id="explicit-model")

    def test_ftu_gate_escalates_instead_of_wrapping(self) -> None:
        client = _FakeBedrockClient(
            raises=client_error("FTUFormNotFilled", operation="InvokeModel")
        )
        with _patch_boto3_session(client), pytest.raises(BedrockFTUFormNotAcceptedError):
            embed_text("hello", model_id="explicit-model")

    @pytest.mark.parametrize(
        "payload",
        [
            b"not json",
            {"no_embedding_key": 1},
            {"embedding": []},
            {"embedding": ["x", "y"]},
            {"embedding": [True, False]},
            {"embedding": "0.5"},
        ],
    )
    def test_malformed_response_raises(self, payload: Any) -> None:
        client = _FakeBedrockClient(payload=payload)
        with (
            _patch_boto3_session(client),
            pytest.raises(EmbeddingError, match="embedding_malformed_response"),
        ):
            embed_text("hello", model_id="explicit-model")

    def test_no_credentials_at_client_build(self) -> None:
        fake_session = mock.MagicMock()
        fake_session.client.side_effect = NoCredentialsError()
        fake_boto3 = mock.MagicMock()
        fake_boto3.Session.return_value = fake_session
        with (
            mock.patch.dict("sys.modules", {"boto3": fake_boto3}),
            pytest.raises(EmbeddingError, match="embedding_no_credentials"),
        ):
            embed_text("hello", model_id="explicit-model")


# ---------------------------------------------------------------------------
# memory.MissionMemoryStore — write path
# ---------------------------------------------------------------------------


class TestWriteMemory:
    def test_item_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch, vector=[0.1, -0.2, 0.3])

        before = int(time.time())
        store.write_memory(
            _session(),
            "complete",
            "criteria_met",
            "Lessons paragraph.",
            ["Follow up A", "Follow up B"],
        )
        after = int(time.time())

        (call,) = client.put_calls
        assert call["TableName"] == "memory-table"
        item = call["Item"]
        assert item["session_id"] == {"S": "mission-0001"}
        assert item["directive"] == {"S": "Reduce validation loss below 0.5 on the demo model"}
        # Write-side shape: the vector attribute IS the L-wrapped form.
        assert item["directive_embedding"] == {"L": [{"N": "0.1"}, {"N": "-0.2"}, {"N": "0.3"}]}
        assert item["lessons"] == {"S": "Lessons paragraph."}
        assert item["recommended_followups"] == {"L": [{"S": "Follow up A"}, {"S": "Follow up B"}]}
        assert item["final_verdict"] == {"S": "complete"}
        assert item["verdict_reason"] == {"S": "criteria_met"}
        assert item["iteration_count"] == {"N": "3"}
        assert item["criteria_summary"] == {"L": [{"S": "loss-under-half"}, {"S": "loss-stable"}]}
        assert item["tool_allowlist"] == {"L": [{"S": "find_examples"}, {"S": "find_docs"}]}
        assert item["created_at"] == {"S": "2026-08-10T12:00:00+00:00"}
        assert item["completed_at"] == {"S": "2026-08-10T12:34:56+00:00"}
        assert item["embedding_model_id"] == {"S": "unit-test-embed-model"}
        assert item["embedding_dimensions"] == {"N": "3"}
        assert item["schema_version"] == {"S": MEMORY_SCHEMA_VERSION}
        ttl = int(item["ttl"]["N"])
        assert (
            before + DEFAULT_RETENTION_DAYS * 86400 <= ttl <= after + DEFAULT_RETENTION_DAYS * 86400
        )

    def test_completed_at_falls_back_to_now(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch)
        session = _session()
        del session["ended_at"]

        store.write_memory(session, "terminate", "max_iterations", "L", [])

        (call,) = client.put_calls
        completed_at = call["Item"]["completed_at"]["S"]
        assert completed_at  # ISO-8601 from the clock, never empty
        assert "T" in completed_at

    def test_resource_not_found_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient(
            put_raises=client_error("ResourceNotFoundException", operation="PutItem")
        )
        store = _make_store(client, monkeypatch)
        with pytest.raises(MissionMemoryUnavailableError, match="not found"):
            store.write_memory(_session(), "complete", "criteria_met", "L", [])

    def test_validation_error_on_write_is_a_hard_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # On the write path ValidationException means a malformed item — a
        # bug, not absent infrastructure — so it must NOT map to unavailable.
        client = _FakeDynamoClient(
            put_raises=client_error("ValidationException", operation="PutItem")
        )
        store = _make_store(client, monkeypatch)
        with pytest.raises(MissionMemoryError) as excinfo:
            store.write_memory(_session(), "complete", "criteria_met", "L", [])
        assert not isinstance(excinfo.value, MissionMemoryUnavailableError)

    def test_no_credentials_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient(put_raises=NoCredentialsError())
        store = _make_store(client, monkeypatch)
        with pytest.raises(MissionMemoryUnavailableError, match="credentials"):
            store.write_memory(_session(), "complete", "criteria_met", "L", [])


# ---------------------------------------------------------------------------
# memory.MissionMemoryStore — search path
# ---------------------------------------------------------------------------


class TestSearchSimilar:
    def test_request_shape_plain_list_not_l_wrapped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch, vector=[0.5, 1.0])

        store.search_similar("similar directive")

        (call,) = client.search_calls
        assert call["TableName"] == "memory-table"
        assert call["IndexName"] == "memory-index"
        assert call["TopK"] == DEFAULT_TOP_K
        # The design's request-shape gotcha, pinned: a plain list of
        # number attribute values — not {"L": [...]}.
        assert call["SearchVector"] == [{"N": "0.5"}, {"N": "1.0"}]
        assert not isinstance(call["SearchVector"], dict)
        assert "SearchConditionExpression" not in call
        assert "ExpressionAttributeValues" not in call

    def test_final_verdict_inline_filter(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch)

        store.search_similar("directive", top_k=5, final_verdict="complete")

        (call,) = client.search_calls
        assert call["TopK"] == 5
        assert call["SearchConditionExpression"] == "final_verdict = :final_verdict"
        assert call["ExpressionAttributeValues"] == {":final_verdict": {"S": "complete"}}

    def test_deserialises_results_to_plain_dicts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        response = {
            "SearchResults": [
                {
                    "Item": {
                        "session_id": {"S": "mission-0009"},
                        "directive": {"S": "old directive"},
                        "lessons": {"S": "what we learned"},
                        "recommended_followups": {"L": [{"S": "next step"}]},
                        "final_verdict": {"S": "complete"},
                        "verdict_reason": {"S": "criteria_met"},
                        "iteration_count": {"N": "4"},
                        "completed_at": {"S": "2026-08-01T00:00:00+00:00"},
                        "directive_embedding": {"L": [{"N": "0.1"}]},
                    },
                    "Score": 0.87,
                }
            ]
        }
        client = _FakeDynamoClient(search_response=response)
        store = _make_store(client, monkeypatch)

        results = store.search_similar("directive")

        (result,) = results
        assert result["session_id"] == "mission-0009"
        assert result["lessons"] == "what we learned"
        assert result["recommended_followups"] == ["next step"]
        assert result["iteration_count"] == 4  # Decimal -> int
        assert isinstance(result["iteration_count"], int)
        assert result["score"] == pytest.approx(0.87)
        # Never surface the raw vector, even if a future projection adds it.
        assert "directive_embedding" not in result

    @pytest.mark.parametrize("code", ["ResourceNotFoundException", "ValidationException"])
    def test_absent_or_backfilling_index_is_unavailable(
        self, code: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeDynamoClient(search_raises=client_error(code, operation="SearchVectors"))
        store = _make_store(client, monkeypatch)
        with pytest.raises(MissionMemoryUnavailableError, match="backfilling"):
            store.search_similar("directive")

    def test_other_client_error_is_a_hard_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient(
            search_raises=client_error("AccessDeniedException", operation="SearchVectors")
        )
        store = _make_store(client, monkeypatch)
        with pytest.raises(MissionMemoryError) as excinfo:
            store.search_similar("directive")
        assert not isinstance(excinfo.value, MissionMemoryUnavailableError)

    def test_endpoint_unreachable_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient(search_raises=BotocoreConnectionError(error="host unreachable"))
        store = _make_store(client, monkeypatch)
        with pytest.raises(MissionMemoryUnavailableError, match="unreachable"):
            store.search_similar("directive")

    @pytest.mark.parametrize("bad", [0, -1, SEARCH_VECTORS_MAX_TOP_K + 1, 500])
    def test_top_k_guard_fires_before_any_call(
        self, bad: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A count SearchVectors would reject never reaches SSM, Bedrock or DynamoDB.

        DynamoDB rejects a TopK above 100 with the ValidationException a
        backfilling index answers, so sent, it would read as "unavailable".
        """
        client = _FakeDynamoClient()
        store = MissionMemoryStore(project_name="widget", embedding_model_id="m", dimensions=3)
        store._client = client
        reads = _fake_ssm(monkeypatch, {"mission-memory-table-name": "t"})
        monkeypatch.setattr(
            memory_module,
            "embed_text",
            lambda *a, **k: pytest.fail("embed_text must not be called"),
        )
        with pytest.raises(MissionMemoryError) as excinfo:
            store.search_similar("directive", top_k=bad)
        assert str(excinfo.value) == (
            f"top_k must be from 1 to 100, got {bad}: DynamoDB's SearchVectors returns at "
            "most 100 results per request"
        )
        assert not isinstance(excinfo.value, MissionMemoryUnavailableError)
        assert reads == []
        assert client.search_calls == []

    def test_the_largest_count_search_vectors_takes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch)

        store.search_similar("directive", top_k=SEARCH_VECTORS_MAX_TOP_K)

        assert client.search_calls[0]["TopK"] == 100

    def test_embedding_error_propagates_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch)

        def _boom(*args: Any, **kwargs: Any) -> list[float]:
            raise EmbeddingError("embedding_transport_failure")

        monkeypatch.setattr(memory_module, "embed_text", _boom)
        with pytest.raises(EmbeddingError, match="embedding_transport_failure"):
            store.search_similar("directive")
        assert client.search_calls == []

    def test_dimension_mismatch_guard(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch, vector=[0.1, 0.2], dimensions=3)
        with pytest.raises(MissionMemoryError, match="does not match") as excinfo:
            store.search_similar("directive")
        assert "needs an embedding model that returns 3-wide vectors" in str(excinfo.value)
        assert client.search_calls == []

    def test_embeds_at_the_width_the_global_stack_creates_the_index_at(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        requested: list[int | None] = []

        def _embed(text: str, *, model_id: str, dimensions: int | None = None) -> list[float]:
            requested.append(dimensions)
            return [0.25] * MISSION_MEMORY_EMBEDDING_DIMENSIONS

        client = _FakeDynamoClient()
        store = MissionMemoryStore("memory-table", "memory-index", embedding_model_id="m", top_k=1)
        store._client = client
        monkeypatch.setattr(memory_module, "embed_text", _embed)

        store.search_similar("directive")

        assert requested == [MISSION_MEMORY_EMBEDDING_DIMENSIONS] == [1024]
        assert len(client.search_calls[0]["SearchVector"]) == 1024


# ---------------------------------------------------------------------------
# memory.MissionMemoryStore — list path
# ---------------------------------------------------------------------------


def _scan_item(session_id: str, completed_at: str) -> dict[str, Any]:
    return {
        "session_id": {"S": session_id},
        "directive": {"S": f"directive for {session_id}"},
        "final_verdict": {"S": "complete"},
        "verdict_reason": {"S": "criteria_met"},
        "iteration_count": {"N": "4"},
        "created_at": {"S": "2026-08-01T00:00:00+00:00"},
        "completed_at": {"S": completed_at},
        "embedding_model_id": {"S": "unit-test-embed-model"},
    }


class TestListMemories:
    def test_paginates_sorts_newest_first_and_projects(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pages = [
            {
                "Items": [
                    _scan_item("sess-old", "2026-07-01T00:00:00+00:00"),
                    _scan_item("sess-new", "2026-08-03T00:00:00+00:00"),
                ],
                "LastEvaluatedKey": {"session_id": {"S": "sess-new"}},
            },
            {"Items": [_scan_item("sess-mid", "2026-07-15T00:00:00+00:00")]},
        ]
        client = _FakeDynamoClient(scan_responses=pages)
        store = _make_store(client, monkeypatch)

        memories = store.list_memories()

        assert [m["session_id"] for m in memories] == ["sess-new", "sess-mid", "sess-old"]
        assert memories[0]["iteration_count"] == 4  # Decimal -> int
        assert len(client.scan_calls) == 2  # followed the pagination cursor
        assert client.scan_calls[1]["ExclusiveStartKey"] == {"session_id": {"S": "sess-new"}}
        for call in client.scan_calls:
            assert call["TableName"] == "memory-table"
            # The embedding vector must never leave DynamoDB on the list path.
            assert "directive_embedding" not in call["ProjectionExpression"]

    def test_limit_caps_after_sorting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        page = {
            "Items": [
                _scan_item("sess-old", "2026-07-01T00:00:00+00:00"),
                _scan_item("sess-new", "2026-08-03T00:00:00+00:00"),
                _scan_item("sess-mid", "2026-07-15T00:00:00+00:00"),
            ]
        }
        client = _FakeDynamoClient(scan_responses=[page])
        store = _make_store(client, monkeypatch)

        memories = store.list_memories(limit=2)

        # The newest two — the cap applies after the sort, not before.
        assert [m["session_id"] for m in memories] == ["sess-new", "sess-mid"]

    def test_limit_guard(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _make_store(_FakeDynamoClient(), monkeypatch)
        with pytest.raises(MissionMemoryError, match="limit"):
            store.list_memories(limit=0)

    def test_resource_not_found_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient(
            scan_raises=client_error("ResourceNotFoundException", operation="Scan")
        )
        store = _make_store(client, monkeypatch)
        with pytest.raises(MissionMemoryUnavailableError, match="not found"):
            store.list_memories()

    def test_no_credentials_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient(scan_raises=NoCredentialsError())
        store = _make_store(client, monkeypatch)
        with pytest.raises(MissionMemoryUnavailableError, match="credentials"):
            store.list_memories()


# ---------------------------------------------------------------------------
# Name / region resolution
# ---------------------------------------------------------------------------


class TestResolution:
    def test_missing_ssm_parameter_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GCO_PROJECT_NAME", "widget")

        def _raise(name: str, **kwargs: Any) -> str:
            raise client_error("ParameterNotFound", operation="GetParameter")

        monkeypatch.setattr("gco.services.aws_ssm.get_ssm_parameter", _raise)
        store = MissionMemoryStore()
        with pytest.raises(
            MissionMemoryUnavailableError, match="/widget/mission-memory-table-name"
        ):
            store._resolve_table_name()

    def test_ssm_names_resolve_lazily_and_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GCO_PROJECT_NAME", raising=False)
        calls: list[str] = []

        def _fake(name: str, **kwargs: Any) -> str:
            calls.append(name)
            return f"resolved:{name}"

        monkeypatch.setattr("gco.services.aws_ssm.get_ssm_parameter", _fake)
        store = MissionMemoryStore()
        assert calls == []  # constructor must not touch SSM
        assert store._resolve_table_name() == "resolved:/gco/mission-memory-table-name"
        assert store._resolve_index_name() == "resolved:/gco/mission-memory-index-name"
        store._resolve_table_name()
        store._resolve_index_name()
        assert calls == [
            "/gco/mission-memory-table-name",
            "/gco/mission-memory-index-name",
        ]

    def test_constructor_names_bypass_ssm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "gco.services.aws_ssm.get_ssm_parameter",
            lambda *a, **k: pytest.fail("SSM must not be called"),
        )
        store = MissionMemoryStore("explicit-table", "explicit-index")
        assert store._resolve_table_name() == "explicit-table"
        assert store._resolve_index_name() == "explicit-index"

    def test_region_resolution_order(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        from gco_mcp.mission import deployment

        for env_var in ("DYNAMODB_REGION", "GLOBAL_REGION", "AWS_REGION", "GCO_GLOBAL_REGION"):
            monkeypatch.delenv(env_var, raising=False)
        deployment.configure(project_root=tmp_path)  # no cdk.json
        assert memory_module._resolve_region() is None

        monkeypatch.setenv("AWS_REGION", "eu-west-1")
        assert memory_module._resolve_region() == "eu-west-1"

        # The global stack's Region comes before AWS_REGION.
        monkeypatch.setenv("GCO_GLOBAL_REGION", "ap-south-1")
        assert memory_module._resolve_region() == "ap-south-1"

        monkeypatch.setenv("GLOBAL_REGION", "us-east-2")
        assert memory_module._resolve_region() == "us-east-2"

        monkeypatch.setenv("DYNAMODB_REGION", "us-west-2")
        assert memory_module._resolve_region() == "us-west-2"


# ---------------------------------------------------------------------------
# Settings the global stack publishes
# ---------------------------------------------------------------------------


class TestSettings:
    def test_a_search_without_a_count_uses_the_published_top_k(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch, project_name="widget")
        reads = _fake_ssm(monkeypatch, {"mission-memory-top-k": "7"})

        store.search_similar("directive")
        store.search_similar("another directive")

        assert [call["TopK"] for call in client.search_calls] == [7, 7]
        assert reads == ["/widget/mission-memory-top-k"]  # read once, then cached

    def test_an_explicit_count_wins_and_skips_the_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch)
        reads = _fake_ssm(monkeypatch, {"mission-memory-top-k": "7"})

        store.search_similar("directive", top_k=2)

        assert client.search_calls[0]["TopK"] == 2
        assert reads == []

    def test_a_write_expires_after_the_published_retention_days(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch, project_name="widget")
        reads = _fake_ssm(monkeypatch, {"mission-memory-retention-days": "30"})

        before = int(time.time())
        store.write_memory(_session(), "complete", "criteria_met", "L", [])
        store.write_memory(_session(session_id="mission-0002"), "complete", "criteria_met", "L", [])
        after = int(time.time())

        for call in client.put_calls:
            ttl = int(call["Item"]["ttl"]["N"])
            assert before + 30 * 86400 <= ttl <= after + 30 * 86400
        assert reads == ["/widget/mission-memory-retention-days"]  # read once, then cached

    def test_a_global_stack_without_the_settings_gets_the_values_mission_always_used(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch)  # its SSM publishes no settings

        before = int(time.time())
        store.write_memory(_session(), "complete", "criteria_met", "L", [])
        store.search_similar("directive")
        after = int(time.time())

        assert client.search_calls[0]["TopK"] == 3
        ttl = int(client.put_calls[0]["Item"]["ttl"]["N"])
        assert before + 365 * 86400 <= ttl <= after + 365 * 86400

    def test_constructor_settings_bypass_ssm(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch, top_k=4, retention_days=10)
        monkeypatch.setattr(
            "gco.services.aws_ssm.get_ssm_parameter",
            lambda *a, **k: pytest.fail("SSM must not be called"),
        )

        before = int(time.time())
        store.write_memory(_session(), "complete", "criteria_met", "L", [])
        store.search_similar("directive")
        after = int(time.time())

        assert client.search_calls[0]["TopK"] == 4
        ttl = int(client.put_calls[0]["Item"]["ttl"]["N"])
        assert before + 10 * 86400 <= ttl <= after + 10 * 86400

    @pytest.mark.parametrize("raw", ["0", "-3", "three", "2.5", ""])
    def test_a_malformed_setting_is_a_hard_error_before_embedding(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch, project_name="widget")
        _fake_ssm(monkeypatch, {"mission-memory-top-k": raw, "mission-memory-retention-days": raw})
        monkeypatch.setattr(
            memory_module,
            "embed_text",
            lambda *a, **k: pytest.fail("embed_text must not be called"),
        )

        with pytest.raises(MissionMemoryError) as search_error:
            store.search_similar("directive")
        with pytest.raises(MissionMemoryError) as write_error:
            store.write_memory(_session(), "complete", "criteria_met", "L", [])

        assert str(search_error.value) == (
            f"SSM parameter /widget/mission-memory-top-k holds {raw!r}, "
            "not an integer from 1 to 100"
        )
        assert str(write_error.value) == (
            f"SSM parameter /widget/mission-memory-retention-days holds {raw!r}, "
            "not a positive integer"
        )
        for excinfo in (search_error, write_error):
            assert not isinstance(excinfo.value, MissionMemoryUnavailableError)
        assert client.search_calls == []
        assert client.put_calls == []

    @pytest.mark.parametrize("raw", [str(SEARCH_VECTORS_MAX_TOP_K + 1), "200"])
    def test_a_published_top_k_above_the_search_vectors_limit_is_a_hard_error(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Sent, DynamoDB would reject every search that names no count as "unavailable".

        The global stack cannot publish such a value (the config loader
        refuses it), but the parameter can be written by hand.
        """
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch, project_name="widget")
        _fake_ssm(monkeypatch, {"mission-memory-top-k": raw})
        embedded: list[str] = []

        def _embed(text: str, **_: Any) -> list[float]:
            embedded.append(text)
            return [0.1, -0.2, 0.3]

        monkeypatch.setattr(memory_module, "embed_text", _embed)

        with pytest.raises(MissionMemoryError) as excinfo:
            store.search_similar("directive")

        assert str(excinfo.value) == (
            f"SSM parameter /widget/mission-memory-top-k holds {raw!r}, "
            "not an integer from 1 to 100"
        )
        assert not isinstance(excinfo.value, MissionMemoryUnavailableError)
        assert embedded == []
        assert client.search_calls == []
        # A count the caller names still searches: only the default is bad.
        store.search_similar("named count", top_k=4)
        assert embedded == ["named count"]
        assert client.search_calls[0]["TopK"] == 4

    def test_published_settings_at_and_above_100(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The limit is top_k's alone: a retention of 3650 days is a TTL like any other."""
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch)
        _fake_ssm(
            monkeypatch,
            {"mission-memory-top-k": "100", "mission-memory-retention-days": "3650"},
        )

        before = int(time.time())
        store.search_similar("directive")
        store.write_memory(_session(), "complete", "criteria_met", "L", [])
        after = int(time.time())

        assert client.search_calls[0]["TopK"] == 100
        ttl = int(client.put_calls[0]["Item"]["ttl"]["N"])
        assert before + 3650 * 86400 <= ttl <= after + 3650 * 86400

    @pytest.mark.parametrize("bad", [0, SEARCH_VECTORS_MAX_TOP_K + 1])
    def test_a_constructor_count_outside_the_range_is_refused(self, bad: int) -> None:
        with pytest.raises(MissionMemoryError, match=f"top_k must be from 1 to 100, got {bad}:"):
            MissionMemoryStore(top_k=bad)

    @pytest.mark.parametrize("code", ["AccessDeniedException", "NotAuthorized"])
    def test_a_caller_not_allowed_to_read_the_settings_gets_the_defaults(
        self, code: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A policy that grants the table and index names only, as earlier releases needed.

        Searches and writes keep working with 3 and 365, each setting is read
        once, and each refusal is one warning that names the parameter and the
        default.
        """
        client = _FakeDynamoClient()
        store = _make_store(client, monkeypatch, project_name="widget")
        reads: list[str] = []

        def _not_allowed(name: str, **kwargs: Any) -> str:
            reads.append(name)
            raise client_error(code, operation="GetParameter")

        monkeypatch.setattr("gco.services.aws_ssm.get_ssm_parameter", _not_allowed)
        caplog.set_level(logging.WARNING, logger=memory_module.__name__)

        before = int(time.time())
        store.search_similar("directive")
        store.search_similar("another directive")
        store.write_memory(_session(), "complete", "criteria_met", "L", [])
        store.write_memory(_session(session_id="mission-0002"), "complete", "criteria_met", "L", [])
        after = int(time.time())

        assert [call["TopK"] for call in client.search_calls] == [3, 3]
        for call in client.put_calls:
            ttl = int(call["Item"]["ttl"]["N"])
            assert before + 365 * 86400 <= ttl <= after + 365 * 86400
        assert reads == ["/widget/mission-memory-top-k", "/widget/mission-memory-retention-days"]
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.name == memory_module.__name__ and record.levelno == logging.WARNING
        ]
        assert warnings == [
            f"Not allowed to read SSM parameter /widget/mission-memory-top-k ({code}); "
            "mission memory uses the default, 3. Allow ssm:GetParameter on it for the "
            "configured value to take effect.",
            f"Not allowed to read SSM parameter /widget/mission-memory-retention-days ({code}); "
            "mission memory uses the default, 365. Allow ssm:GetParameter on it for the "
            "configured value to take effect.",
        ]

    def test_a_name_the_caller_may_not_read_still_fails_the_lookup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The table and index names are required, so only the settings fall back."""
        store = MissionMemoryStore(project_name="widget")

        def _denied(name: str, **kwargs: Any) -> str:
            raise client_error("AccessDeniedException", operation="GetParameter")

        monkeypatch.setattr("gco.services.aws_ssm.get_ssm_parameter", _denied)
        for resolve, suffix in (
            (store._resolve_table_name, "mission-memory-table-name"),
            (store._resolve_index_name, "mission-memory-index-name"),
        ):
            with pytest.raises(
                MissionMemoryError, match=f"SSM lookup for /widget/{suffix} failed"
            ) as excinfo:
                resolve()
            assert not isinstance(excinfo.value, MissionMemoryUnavailableError)

    def test_other_setting_lookup_failures_map_like_name_lookups(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = MissionMemoryStore("memory-table", "memory-index", project_name="widget")

        def _throttled(name: str, **kwargs: Any) -> str:
            raise client_error("ThrottlingException", operation="GetParameter")

        monkeypatch.setattr("gco.services.aws_ssm.get_ssm_parameter", _throttled)
        with pytest.raises(
            MissionMemoryError, match="SSM lookup for /widget/mission-memory-top-k failed"
        ) as excinfo:
            store._resolve_top_k()
        assert not isinstance(excinfo.value, MissionMemoryUnavailableError)

        def _unreachable(name: str, **kwargs: Any) -> str:
            raise BotocoreConnectionError(error="host unreachable")

        monkeypatch.setattr("gco.services.aws_ssm.get_ssm_parameter", _unreachable)
        with pytest.raises(
            MissionMemoryUnavailableError,
            match="SSM unreachable resolving /widget/mission-memory-retention-days",
        ):
            store._resolve_retention_days()

    def test_a_deployment_without_the_feature_never_reads_a_setting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = MissionMemoryStore(project_name="widget", embedding_model_id="m", dimensions=3)
        reads = _fake_ssm(monkeypatch)  # no table name either

        with pytest.raises(
            MissionMemoryUnavailableError, match="/widget/mission-memory-table-name"
        ):
            store.search_similar("directive")
        with pytest.raises(
            MissionMemoryUnavailableError, match="/widget/mission-memory-table-name"
        ):
            store.write_memory(_session(), "complete", "criteria_met", "L", [])

        assert reads == ["/widget/mission-memory-table-name"] * 2


# ---------------------------------------------------------------------------
# Runtime defaults mirror the config loader's
# ---------------------------------------------------------------------------


class TestDefaultsMirrorConfig:
    def test_runtime_defaults_agree_with_the_config_loader(
        self, valid_cdk_context: dict[str, Any]
    ) -> None:
        # A missing settings parameter must behave like a missing cdk.json
        # key, so the fallbacks are the loader's defaults (also the values
        # Mission used before the global stack published them).
        context = {
            key: value for key, value in valid_cdk_context.items() if key != "mission_memory"
        }
        defaults = ConfigLoader.from_context(context).get_mission_memory_config()
        assert defaults["top_k"] == DEFAULT_TOP_K
        assert defaults["retention_days"] == DEFAULT_RETENTION_DAYS
        # The vector width is not configuration: the store embeds at the one
        # width the global stack creates the index at.
        assert "dimensions" not in defaults
        assert MissionMemoryStore()._dimensions == MISSION_MEMORY_EMBEDDING_DIMENSIONS


# ---------------------------------------------------------------------------
# Floci placeholder
# ---------------------------------------------------------------------------


@pytest.mark.skip(reason="Floci does not implement SearchVectors")
def test_floci_search_vectors_placeholder() -> None:
    """Placeholder so the deferred Floci coverage is visible in pytest output.

    The Floci emulator layer (``GCO_FLOCI_ENDPOINT``, see
    ``docs/FLOCI_TESTING.md``) exercises the production DynamoDB stores
    over the real wire protocol, but it does not implement the
    ``SearchVectors`` API, so the mission-memory *search* path cannot be
    emulator-tested; an AWS-credentialed smoke test covers it instead.
    The plain-DynamoDB write and list paths ARE emulator-tested — see
    ``tests/test_floci_mission_memory.py``, which also pins the
    SearchVectors gap itself as a typed error.
    """
