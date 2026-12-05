"""Tests for the `gco vector` CLI: the `VectorStoreClient` core
(`cli/vector_store.py`) with stubbed clients — SearchVectors request shape
(plain N-attr `SearchVector`, `--source` inline condition) and response parse,
the building-index/absent-table → unavailable taxonomy, search counts held to
1-100, the most results one `SearchVectors` request returns (the client refuses
another before any call, `--top-k` as a usage error), status describe walk
(defensive vector-index key scan), ingest
upload/suffix-refusal/duplicate-file-name refusal (case-sensitive
keys)/`--wait` polling with real pagination cursors, cached SSM resolution with
the ParameterNotFound hint; the deployed settings (uploads under the corpus
prefix the global stack publishes, queries embedded with its model at its
width, each read once by the operation that needs it, the defaults with a
warning for a global stack that publishes none or a parameter the caller may not
read, other SSM failures and a width that is not a positive integer refused,
nothing uploaded without a deployed store); the deployment target against moto
(a non-`gco` cdk.json project found in its global Region while `AWS_REGION`
names another, `--region` retargeting only the data client,
`GCO_PROJECT_NAME`/`GCO_GLOBAL_REGION` and the
`DYNAMODB_REGION`/`GLOBAL_REGION` precedence, the hint naming the project's
global stack, the library's environment-only fallback, `gco vector ingest` and
`search` following the deployed prefix, model and width); the click veneer via
CliRunner (option forwarding, envelopes, exit codes); the
client-defaults-vs-`cdk.json` `vector_store` block agreement; and the
cross-implementation Titan embedding contract pinning the CLI, the ingest
Lambda, and mission memory's embedder to one request shape.

Tests for the gco vector CLI: the VectorStoreClient core (cli/vector_store.py)
with stubbed AWS clients, the click veneer (cli/commands/vector_cmd.py) via
CliRunner, the defaults-vs-cdk.json agreement, and the cross-implementation
Titan embedding contract that keeps query vectors and corpus vectors from ever
diverging in request shape.
"""

import functools
import hashlib
import io
import json
import logging
import re
import subprocess
from pathlib import Path
from types import ModuleType

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from click.testing import CliRunner
from hypothesis import given
from hypothesis import strategies as st
from moto import mock_aws

import cli.vector_store as vector_store_module
from cli.commands.vector_cmd import vector as vector_group
from cli.main import cli
from cli.vector_store import (
    DEFAULT_CORPUS_PREFIX,
    DEFAULT_DIMENSIONS,
    DEFAULT_EMBEDDING_MODEL_ID,
    VectorStoreClient,
    VectorStoreError,
    VectorStoreUnavailableError,
    demo_corpus_paths,
)
from gco.vector_search import SEARCH_VECTORS_MAX_TOP_K
from tests._aws import client_error

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_DIMS = 4
_MODEL = "amazon.titan-embed-text-v2:0"


class _FakeBedrock:
    def __init__(self, dims=_DIMS):
        self.dims = dims
        self.bodies = []
        self.model_ids = []

    def invoke_model(self, modelId, body, contentType, accept):
        self.model_ids.append(modelId)
        self.bodies.append(json.loads(body))
        digest = hashlib.sha256(self.bodies[-1]["inputText"].encode()).digest()
        # The 32 digest bytes repeat for a width above 32.
        vector = [digest[i % len(digest)] / 255.0 for i in range(self.dims)]
        return {"body": io.BytesIO(json.dumps({"embedding": vector}).encode())}


class _FakeDynamo:
    def __init__(self, search_response=None, describe=None, scan_pages=None, error=None):
        self.search_response = search_response or {"SearchResults": []}
        self.describe = describe
        self.scan_pages = list(scan_pages or [])
        self.error = error
        self.search_requests = []
        self.scan_requests = []

    def search_vectors(self, **request):
        self.search_requests.append(request)
        if self.error is not None:
            raise self.error
        return self.search_response

    def describe_table(self, TableName):
        if self.error is not None:
            raise self.error
        return {"Table": self.describe}

    def scan(self, **request):
        self.scan_requests.append(request)
        if self.error is not None:
            raise self.error
        return self.scan_pages.pop(0) if self.scan_pages else {"Count": 0}


class _FakeS3:
    def __init__(self):
        self.puts = []

    def put_object(self, Bucket, Key, Body):
        self.puts.append((Bucket, Key, Body))


def _client(**kwargs):
    """A client with names and settings injected so SSM is never consulted."""
    defaults = {
        "table_name": "gco-vector-store",
        "index_name": "corpus-embedding-index",
        "bucket_name": "shared-bucket",
        "dimensions": _DIMS,
        "embedding_model_id": _MODEL,
        "corpus_prefix": DEFAULT_CORPUS_PREFIX,
    }
    defaults.update(kwargs)
    client = VectorStoreClient(**defaults)
    client._bedrock_client = _FakeBedrock(dims=int(defaults["dimensions"]))
    return client


class TestSearch:
    def test_request_shape_and_response_parse(self):
        store = _client()
        store._dynamodb_client = _FakeDynamo(
            search_response={
                "SearchResults": [
                    {
                        "Item": {
                            "doc_id": {"S": "abc#0000"},
                            "text": {"S": "hello"},
                            "source": {"S": "vector-corpus/a.md"},
                            "chunk_index": {"N": "0"},
                            "embedding": {"L": [{"N": "0.5"}]},
                        },
                        "Score": 0.125,
                    }
                ]
            }
        )

        results = store.search("query text", top_k=2)

        (request,) = store._dynamodb_client.search_requests
        assert request["TableName"] == "gco-vector-store"
        assert request["IndexName"] == "corpus-embedding-index"
        assert request["TopK"] == 2
        # SearchVector is a PLAIN list of number attrs (the {"L": ...}
        # wrapper is a write-side shape) — live-verified in the spike.
        assert len(request["SearchVector"]) == _DIMS
        assert all(set(component) == {"N"} for component in request["SearchVector"])
        assert "SearchConditionExpression" not in request

        (item,) = results
        assert item["doc_id"] == "abc#0000"
        assert item["text"] == "hello"
        assert item["chunk_index"] == 0
        assert item["score"] == 0.125
        # The vector never reaches terminal output, even if a recreated
        # index projects it.
        assert "embedding" not in item

    def test_source_filter_rides_as_inline_condition(self):
        store = _client()
        store._dynamodb_client = _FakeDynamo()

        store.search("q", source="vector-corpus/a.md")

        (request,) = store._dynamodb_client.search_requests
        # ``source`` is a DynamoDB reserved keyword: the live service
        # rejects the bare name in a SearchConditionExpression, so the
        # filter must ride behind an ExpressionAttributeNames alias.
        assert request["SearchConditionExpression"] == "#source = :source"
        assert request["ExpressionAttributeNames"] == {"#source": "source"}
        assert request["ExpressionAttributeValues"] == {":source": {"S": "vector-corpus/a.md"}}

    @pytest.mark.parametrize("code", ["ValidationException", "ResourceNotFoundException"])
    def test_building_index_maps_to_unavailable(self, code):
        # SearchVectors answers ValidationException for several minutes
        # after first deploy while the index builds (spike finding); that
        # must read as "not there yet", not a hard failure.
        store = _client()
        store._dynamodb_client = _FakeDynamo(error=client_error(code))

        with pytest.raises(VectorStoreUnavailableError, match=code):
            store.search("q")

    def test_other_client_errors_stay_hard_failures(self):
        store = _client()
        store._dynamodb_client = _FakeDynamo(error=client_error("AccessDeniedException"))

        with pytest.raises(VectorStoreError, match="search failed") as exc_info:
            store.search("q")
        assert not isinstance(exc_info.value, VectorStoreUnavailableError)

    def test_endpoint_fault_maps_to_unavailable(self):
        store = _client()
        store._dynamodb_client = _FakeDynamo(
            error=EndpointConnectionError(endpoint_url="https://example.invalid")
        )

        with pytest.raises(VectorStoreUnavailableError, match="unreachable"):
            store.search("q")

    @pytest.mark.parametrize("bad", [0, -1, SEARCH_VECTORS_MAX_TOP_K + 1, 500])
    def test_rejects_a_top_k_outside_the_range_before_any_call(self, bad):
        # SearchVectors returns at most 100 results and answers a larger TopK
        # with the ValidationException of a building index, which would read
        # as "unavailable".
        store = _client()
        store._dynamodb_client = _FakeDynamo()
        with pytest.raises(VectorStoreError) as exc_info:
            store.search("q", top_k=bad)
        assert str(exc_info.value) == (
            f"top_k must be from 1 to 100, got {bad}: DynamoDB's SearchVectors returns at "
            "most 100 results per request"
        )
        assert not isinstance(exc_info.value, VectorStoreUnavailableError)
        assert store._bedrock_client.bodies == []
        assert store._dynamodb_client.search_requests == []

    def test_the_largest_count_search_vectors_takes(self):
        store = _client()
        store._dynamodb_client = _FakeDynamo()
        store.search("q", top_k=SEARCH_VECTORS_MAX_TOP_K)
        assert store._dynamodb_client.search_requests[0]["TopK"] == 100

    def test_width_mismatch_is_a_hard_error_with_remediation(self):
        store = _client()
        store._bedrock_client = _FakeBedrock(dims=_DIMS + 1)
        with pytest.raises(VectorStoreError, match="one-way doors"):
            store.search("q")

    def test_empty_query_is_rejected(self):
        store = _client()
        with pytest.raises(VectorStoreError, match="non-empty"):
            store.search("   ")


class TestStatus:
    def test_reports_table_replicas_and_index(self):
        store = _client()
        store._dynamodb_client = _FakeDynamo(
            describe={
                "TableStatus": "ACTIVE",
                "ItemCount": 7,
                "Replicas": [
                    {"RegionName": "us-east-2", "ReplicaStatus": "ACTIVE"},
                    {"RegionName": "us-east-1", "ReplicaStatus": "CREATING"},
                ],
                "VectorIndexes": [
                    {"IndexName": "corpus-embedding-index", "IndexStatus": "CREATING"}
                ],
            }
        )

        status = store.status()

        assert status["table_name"] == "gco-vector-store"
        assert status["table_status"] == "ACTIVE"
        assert status["item_count"] == 7
        assert status["index_status"] == "CREATING"
        assert status["replicas"] == [
            {"region": "us-east-2", "status": "ACTIVE"},
            {"region": "us-east-1", "status": "CREATING"},
        ]

    def test_absent_index_key_degrades_to_not_visible(self):
        store = _client()
        store._dynamodb_client = _FakeDynamo(
            describe={"TableStatus": "ACTIVE", "ItemCount": 0, "Replicas": []}
        )

        assert store.status()["index_status"] == "NOT_VISIBLE"

    def test_missing_table_maps_to_unavailable(self):
        store = _client()
        store._dynamodb_client = _FakeDynamo(error=client_error("ResourceNotFoundException"))

        with pytest.raises(VectorStoreUnavailableError, match="not found"):
            store.status()


class TestIngest:
    def test_uploads_under_the_corpus_prefix(self, tmp_path):
        doc = tmp_path / "guide.md"
        doc.write_text("# Guide\n\nBody.")
        store = _client()
        store._s3_client = _FakeS3()

        summary = store.ingest([doc])

        assert summary == {"bucket": "shared-bucket", "uploaded": ["vector-corpus/guide.md"]}
        ((bucket, key, body),) = store._s3_client.puts
        assert (bucket, key) == ("shared-bucket", "vector-corpus/guide.md")
        assert body == doc.read_bytes()

    def test_refuses_uningestible_suffixes_before_any_upload(self, tmp_path):
        doc = tmp_path / "diagram.png"
        doc.write_bytes(b"\x89PNG")
        store = _client()
        store._s3_client = _FakeS3()

        with pytest.raises(VectorStoreError, match="unsupported suffix"):
            store.ingest([doc])
        assert store._s3_client.puts == []

    def test_refuses_an_empty_batch(self):
        with pytest.raises(VectorStoreError, match="nothing to ingest"):
            _client().ingest([])

    def test_refuses_two_files_with_one_name_before_any_upload(self, tmp_path):
        # The object key is the corpus prefix plus the file name, so both
        # files would land on vector-corpus/README.md and the second upload
        # would silently replace the first document. The message names no
        # prefix: the check runs before the client reads the deployed one.
        first = tmp_path / "team-a" / "README.md"
        second = tmp_path / "team-b" / "README.md"
        for path, body in ((first, "runbook A"), (second, "runbook B")):
            path.parent.mkdir()
            path.write_text(body)
        store = _client()
        store._s3_client = _FakeS3()

        with pytest.raises(
            VectorStoreError, match=re.escape("as README.md under the corpus prefix")
        ) as exc_info:
            store.ingest([first, second])

        assert f"{first} and {second} would both upload" in str(exc_info.value)
        assert store._s3_client.puts == []

    def test_names_that_differ_only_in_case_are_distinct_keys(self, tmp_path):
        # S3 keys are case-sensitive: README.md and readme.md do not collide.
        upper = tmp_path / "a" / "README.md"
        lower = tmp_path / "b" / "readme.md"
        for path in (upper, lower):
            path.parent.mkdir()
            path.write_text(path.name)
        store = _client()
        store._s3_client = _FakeS3()

        summary = store.ingest([upper, lower])

        assert summary["uploaded"] == ["vector-corpus/README.md", "vector-corpus/readme.md"]

    def test_wait_polls_until_every_source_has_chunks(self, tmp_path, monkeypatch):
        doc = tmp_path / "a.txt"
        doc.write_text("text")
        store = _client()
        store._s3_client = _FakeS3()
        store._dynamodb_client = _FakeDynamo(scan_pages=[{"Count": 0}, {"Count": 3}])
        monkeypatch.setattr(vector_store_module.time, "sleep", lambda _s: None)

        summary = store.ingest([doc], wait_timeout_seconds=60)

        assert summary["chunks_by_source"] == {"vector-corpus/a.txt": 3}
        assert summary["timed_out"] is False
        (first, second) = store._dynamodb_client.scan_requests
        assert first["Select"] == "COUNT"
        assert first["ExpressionAttributeValues"] == {":source": {"S": "vector-corpus/a.txt"}}
        assert second == first

    def test_wait_times_out_honestly(self, tmp_path, monkeypatch):
        doc = tmp_path / "a.txt"
        doc.write_text("text")
        store = _client()
        store._s3_client = _FakeS3()
        store._dynamodb_client = _FakeDynamo(scan_pages=[])  # always Count 0
        monkeypatch.setattr(vector_store_module.time, "sleep", lambda _s: None)
        clock = iter(range(0, 10_000, 2))
        monkeypatch.setattr(vector_store_module.time, "monotonic", lambda: float(next(clock)))

        summary = store.ingest([doc], wait_timeout_seconds=5)

        assert summary["timed_out"] is True
        assert summary["chunks_by_source"] == {"vector-corpus/a.txt": 0}

    def test_wait_follows_scan_pagination_cursors(self, tmp_path, monkeypatch):
        doc = tmp_path / "a.txt"
        doc.write_text("text")
        store = _client()
        store._s3_client = _FakeS3()
        store._dynamodb_client = _FakeDynamo(
            scan_pages=[
                {"Count": 1, "LastEvaluatedKey": {"doc_id": {"S": "x"}}},
                {"Count": 2},
            ]
        )
        monkeypatch.setattr(vector_store_module.time, "sleep", lambda _s: None)

        summary = store.ingest([doc], wait_timeout_seconds=60)

        assert summary["chunks_by_source"] == {"vector-corpus/a.txt": 3}
        (_, second) = store._dynamodb_client.scan_requests
        assert second["ExclusiveStartKey"] == {"doc_id": {"S": "x"}}


@functools.cache
def _ingest_lambda() -> ModuleType:
    """``lambda/vector-ingest/handler.py`` (pure chunking code, loaded once)."""
    from tests._lambda_imports import load_lambda_module

    return load_lambda_module("vector-ingest")


@st.composite
def _corpus_texts(draw: st.DrawFn) -> str:
    """Paragraph-shaped text around the chunker's 2,000-character boundaries."""
    lengths = draw(st.lists(st.integers(min_value=0, max_value=4_500), max_size=12))
    separators = st.sampled_from(["\n\n", "\r\n\r\n", "\n\n\n", "\n", " \n \n"])
    text = ""
    for length in lengths:
        text += "x" * length + draw(separators)
    return text + draw(st.text(max_size=40))


class TestIngestLimits:
    """``ingest`` refuses what the ingest Lambda would refuse, before any upload.

    The Lambda fails an object over ``MAX_OBJECT_BYTES`` or with more than
    ``MAX_CHUNKS_PER_OBJECT`` chunks without writing a chunk, so ``--wait``
    could only time out on it.
    """

    def test_the_limits_are_the_ingest_lambdas(self):
        handler = _ingest_lambda()
        assert vector_store_module._INGEST_MAX_OBJECT_BYTES == handler.MAX_OBJECT_BYTES
        assert vector_store_module._INGEST_MAX_CHUNKS == handler.MAX_CHUNKS_PER_OBJECT
        assert vector_store_module._INGEST_MAX_CHUNK_CHARS == handler.MAX_CHUNK_CHARS

    @given(text=_corpus_texts())
    def test_the_chunk_count_is_the_ingest_lambdas(self, text):
        assert vector_store_module._text_chunk_count(text) == len(_ingest_lambda().chunk_text(text))

    @pytest.mark.parametrize(
        ("name", "body", "message"),
        [
            pytest.param(
                "big.txt",
                b"x" * (4 * 1024 * 1024 + 1),
                "4194305 bytes, over the 4194304-byte",
                id="size",
            ),
            pytest.param(
                "long.md", "\n\n".join(["x" * 1999] * 501).encode(), "501 chunks", id="text-chunks"
            ),
            pytest.param("lines.jsonl", b'{"text": "x"}\n' * 501, "501 chunks", id="jsonl-chunks"),
        ],
    )
    def test_refuses_an_oversized_file_before_any_upload(self, tmp_path, name, body, message):
        small = tmp_path / "small.md"
        small.write_text("# Small\n\nBody.")
        doc = tmp_path / name
        doc.write_bytes(body)
        store = _client()
        store._s3_client = _FakeS3()

        with pytest.raises(VectorStoreError, match=re.escape(f"{name}: {message}")):
            store.ingest([small, doc])
        assert store._s3_client.puts == []

    def test_a_file_at_the_limits_is_uploaded(self, tmp_path):
        text = tmp_path / "long.md"
        text.write_text("\n\n".join(["x" * 1999] * 500))
        lines = tmp_path / "lines.jsonl"
        lines.write_bytes(b'{"text": "x"}\n' * 500 + b"\n\n")
        store = _client()
        store._s3_client = _FakeS3()

        summary = store.ingest([text, lines])

        assert summary["uploaded"] == ["vector-corpus/long.md", "vector-corpus/lines.jsonl"]


class TestSsmResolution:
    def test_parameter_not_found_maps_to_unavailable_with_hint(self, monkeypatch):
        def _missing(name, *, region=None):
            raise client_error("ParameterNotFound")

        monkeypatch.setattr("gco.services.aws_ssm.get_ssm_parameter", _missing)
        store = VectorStoreClient()

        with pytest.raises(VectorStoreUnavailableError, match=re.escape("vector_store.enabled")):
            store.search("q")

    def test_names_resolve_once_and_are_cached(self, monkeypatch):
        calls = []

        def _resolver(name, *, region=None):
            calls.append(name)
            return f"resolved-{name.rsplit('/', 1)[-1]}"

        monkeypatch.setattr("gco.services.aws_ssm.get_ssm_parameter", _resolver)
        store = VectorStoreClient(dimensions=_DIMS, embedding_model_id=_MODEL)
        store._bedrock_client = _FakeBedrock()
        store._dynamodb_client = _FakeDynamo()

        store.search("q")
        store.search("q")

        assert calls == ["/gco/vector-store-table-name", "/gco/vector-store-index-name"]
        assert store._dynamodb_client.search_requests[0]["TableName"] == (
            "resolved-vector-store-table-name"
        )


#: The names a deployment with the vector store publishes (the cluster-shared
#: bucket's are there with or without it), by parameter name after the project.
_DEPLOYED_NAMES = {
    "vector-store-table-name": "gco-vector-store",
    "vector-store-index-name": "corpus-embedding-index",
    "cluster-shared-bucket/name": "shared-bucket",
    "cluster-shared-bucket/region": "us-east-2",
}


def _fake_ssm(monkeypatch, values, *, errors=None):
    """Answer ``get_ssm_parameter`` from ``values``, else ParameterNotFound.

    ``values`` and ``errors`` are keyed by the parameter name after the
    project. Returns the list of names read, in order.
    """
    reads = []

    def _get(name, *, region=None):
        reads.append(name)
        suffix = name.split("/", 2)[2]
        if errors and suffix in errors:
            raise errors[suffix]
        if suffix in values:
            return values[suffix]
        raise client_error("ParameterNotFound")

    monkeypatch.setattr("gco.services.aws_ssm.get_ssm_parameter", _get)
    return reads


class TestDeployedSettings:
    """The corpus prefix, model and width come from what the global stack publishes.

    The ingest Lambda watches the deployed ``vector_store.corpus_prefix`` and
    embeds with the deployed model and width; the client used to upload under
    ``vector-corpus/`` and embed queries with the default model at 1024 whatever
    the deployment said.
    """

    def test_ingest_uploads_and_waits_under_the_published_prefix(self, monkeypatch, tmp_path):
        reads = _fake_ssm(
            monkeypatch, {**_DEPLOYED_NAMES, "vector-store-corpus-prefix": "team-docs/"}
        )
        doc = tmp_path / "guide.md"
        doc.write_text("# Guide\n\nBody.")
        store = VectorStoreClient()
        store._s3_client = _FakeS3()
        store._dynamodb_client = _FakeDynamo(scan_pages=[{"Count": 2}])

        summary = store.ingest([doc], wait_timeout_seconds=60)

        assert summary["uploaded"] == ["team-docs/guide.md"]
        assert summary["chunks_by_source"] == {"team-docs/guide.md": 2}
        assert [key for _bucket, key, _body in store._s3_client.puts] == ["team-docs/guide.md"]
        (scan,) = store._dynamodb_client.scan_requests
        assert scan["ExpressionAttributeValues"] == {":source": {"S": "team-docs/guide.md"}}
        # The table name first (no store, no upload), each name read once.
        assert reads == [
            "/gco/vector-store-table-name",
            "/gco/vector-store-corpus-prefix",
            "/gco/cluster-shared-bucket/name",
            "/gco/cluster-shared-bucket/region",
        ]

    @pytest.mark.parametrize(
        ("model_id", "width", "body"),
        [
            # Titan V2 takes the width in the request ...
            ("amazon.titan-embed-text-v2:0", 512, {"inputText": "q", "dimensions": 512}),
            # ... V1 has one width, 1536, and gets the bare body.
            ("amazon.titan-embed-text-v1", 1536, {"inputText": "q"}),
        ],
    )
    def test_search_embeds_with_the_published_model_and_width(
        self, monkeypatch, model_id, width, body
    ):
        reads = _fake_ssm(
            monkeypatch,
            {
                **_DEPLOYED_NAMES,
                "vector-store-embedding-model-id": model_id,
                "vector-store-dimensions": str(width),
            },
        )
        store = VectorStoreClient()
        store._bedrock_client = _FakeBedrock(dims=width)
        store._dynamodb_client = _FakeDynamo()

        store.search("q")
        store.search("q")

        assert store._bedrock_client.model_ids == [model_id, model_id]
        assert store._bedrock_client.bodies == [body, body]
        assert len(store._dynamodb_client.search_requests[0]["SearchVector"]) == width
        # After the names, once per client, and never the upload prefix.
        assert reads == [
            "/gco/vector-store-table-name",
            "/gco/vector-store-index-name",
            "/gco/vector-store-embedding-model-id",
            "/gco/vector-store-dimensions",
        ]

    def test_status_reads_no_setting(self, monkeypatch):
        reads = _fake_ssm(monkeypatch, _DEPLOYED_NAMES)
        store = VectorStoreClient()
        store._dynamodb_client = _FakeDynamo(
            describe={"TableStatus": "ACTIVE", "ItemCount": 0, "Replicas": []}
        )

        store.status()

        assert reads == ["/gco/vector-store-table-name", "/gco/vector-store-index-name"]

    def test_given_settings_are_not_read(self, monkeypatch, tmp_path):
        reads = _fake_ssm(monkeypatch, _DEPLOYED_NAMES)
        doc = tmp_path / "a.md"
        doc.write_text("text")
        store = VectorStoreClient(
            embedding_model_id=_MODEL, dimensions=_DIMS, corpus_prefix="given/"
        )
        store._s3_client = _FakeS3()
        store._bedrock_client = _FakeBedrock()
        store._dynamodb_client = _FakeDynamo()

        assert store.ingest([doc])["uploaded"] == ["given/a.md"]
        store.search("q")

        assert not [name for name in reads if "corpus-prefix" in name or "embedding" in name]
        assert "/gco/vector-store-dimensions" not in reads

    def test_a_global_stack_that_publishes_no_settings_gets_the_defaults(
        self, monkeypatch, tmp_path, caplog
    ):
        # A global stack deployed by an earlier release publishes the names only.
        _fake_ssm(monkeypatch, _DEPLOYED_NAMES)
        doc = tmp_path / "a.md"
        doc.write_text("text")
        store = VectorStoreClient()
        store._s3_client = _FakeS3()
        store._bedrock_client = _FakeBedrock(dims=DEFAULT_DIMENSIONS)
        store._dynamodb_client = _FakeDynamo()

        with caplog.at_level(logging.WARNING, logger="cli.vector_store"):
            summary = store.ingest([doc])
            store.search("q")
            store.search("q")

        assert summary["uploaded"] == [f"{DEFAULT_CORPUS_PREFIX}a.md"]
        assert store._bedrock_client.model_ids == [DEFAULT_EMBEDDING_MODEL_ID] * 2
        assert store._bedrock_client.bodies[0]["dimensions"] == DEFAULT_DIMENSIONS
        # One warning per setting, naming its parameter, not one per call.
        warnings = [record.getMessage() for record in caplog.records]
        assert len(warnings) == 3
        for suffix, default in (
            ("corpus-prefix", DEFAULT_CORPUS_PREFIX),
            ("embedding-model-id", DEFAULT_EMBEDDING_MODEL_ID),
            ("dimensions", str(DEFAULT_DIMENSIONS)),
        ):
            assert any(
                f"/gco/vector-store-{suffix} not found" in warning and repr(default) in warning
                for warning in warnings
            ), warnings

    @pytest.mark.parametrize("code", ["AccessDeniedException", "NotAuthorized"])
    def test_a_setting_the_caller_may_not_read_gets_the_default(
        self, monkeypatch, tmp_path, caplog, code
    ):
        # An IAM policy written for an earlier release allows the names only.
        _fake_ssm(
            monkeypatch,
            {**_DEPLOYED_NAMES, "vector-store-corpus-prefix": "team-docs/"},
            errors={"vector-store-corpus-prefix": client_error(code)},
        )
        doc = tmp_path / "a.md"
        doc.write_text("text")
        store = VectorStoreClient()
        store._s3_client = _FakeS3()

        with caplog.at_level(logging.WARNING, logger="cli.vector_store"):
            summary = store.ingest([doc])

        assert summary["uploaded"] == [f"{DEFAULT_CORPUS_PREFIX}a.md"]
        (warning,) = [record.getMessage() for record in caplog.records]
        assert f"Not allowed to read SSM parameter /gco/vector-store-corpus-prefix ({code})" in (
            warning
        )
        assert "ssm:GetParameter" in warning

    @pytest.mark.parametrize(
        ("error", "exception", "message"),
        [
            (
                client_error("ThrottlingException"),
                VectorStoreError,
                "SSM lookup for /gco/vector-store-corpus-prefix failed",
            ),
            (
                EndpointConnectionError(endpoint_url="https://ssm.example.invalid"),
                VectorStoreUnavailableError,
                "SSM unreachable resolving /gco/vector-store-corpus-prefix",
            ),
        ],
    )
    def test_other_failures_reading_a_setting_stop_before_any_upload(
        self, monkeypatch, tmp_path, error, exception, message
    ):
        _fake_ssm(monkeypatch, _DEPLOYED_NAMES, errors={"vector-store-corpus-prefix": error})
        doc = tmp_path / "a.md"
        doc.write_text("text")
        store = VectorStoreClient()
        store._s3_client = _FakeS3()

        with pytest.raises(exception, match=re.escape(message)) as exc_info:
            store.ingest([doc])

        assert isinstance(exc_info.value, VectorStoreUnavailableError) is (
            exception is VectorStoreUnavailableError
        )
        assert store._s3_client.puts == []

    @pytest.mark.parametrize("raw", ["wide", "0", "-8"])
    def test_a_published_width_that_is_not_a_positive_integer_is_refused(self, monkeypatch, raw):
        _fake_ssm(monkeypatch, {**_DEPLOYED_NAMES, "vector-store-dimensions": raw})
        store = VectorStoreClient(embedding_model_id=_MODEL)
        store._bedrock_client = _FakeBedrock()
        store._dynamodb_client = _FakeDynamo()

        with pytest.raises(
            VectorStoreError,
            match=re.escape(
                f"SSM parameter /gco/vector-store-dimensions holds {raw!r}, not a positive integer"
            ),
        ):
            store.search("q")

        assert store._bedrock_client.bodies == []
        assert store._dynamodb_client.search_requests == []

    def test_ingest_without_a_deployed_store_uploads_nothing(self, monkeypatch, tmp_path):
        # The cluster-shared bucket is always on; the vector store is not.
        reads = _fake_ssm(
            monkeypatch,
            {
                "cluster-shared-bucket/name": "shared-bucket",
                "cluster-shared-bucket/region": "us-east-2",
            },
        )
        doc = tmp_path / "a.md"
        doc.write_text("text")
        store = VectorStoreClient()
        store._s3_client = _FakeS3()

        with pytest.raises(
            VectorStoreUnavailableError, match=re.escape("/gco/vector-store-table-name not found")
        ):
            store.ingest([doc])

        assert store._s3_client.puts == []
        assert reads == ["/gco/vector-store-table-name"]


_ACME_CDK = {
    "app": "python3 app.py",
    "context": {
        "project_name": "acme",
        "deployment_regions": {
            "global": "us-east-2",
            "api_gateway": "us-east-2",
            "monitoring": "us-east-2",
            "regional": ["us-west-2"],
        },
    },
}


def _vector_store(region="us-east-2", *, project="acme", items=0, parameters=True, settings=None):
    """Create what a global stack creates for the vector store in ``region``.

    ``parameters=False`` creates only the table, the shape of a replica
    Region: the global stack publishes the SSM names in its own Region.
    ``settings`` maps ``corpus-prefix``, ``embedding-model-id`` or
    ``dimensions`` to the value published as ``/<project>/vector-store-<key>``;
    without it the parameters are those of a global stack deployed by an
    earlier release, the names only.
    """
    table_name = f"{project}-vector-store"
    if parameters:
        ssm = boto3.client("ssm", region_name=region)
        ssm.put_parameter(
            Name=f"/{project}/vector-store-table-name", Value=table_name, Type="String"
        )
        ssm.put_parameter(
            Name=f"/{project}/vector-store-index-name",
            Value="corpus-embedding-index",
            Type="String",
        )
        for key, value in (settings or {}).items():
            ssm.put_parameter(
                Name=f"/{project}/vector-store-{key}", Value=str(value), Type="String"
            )
    dynamodb = boto3.client("dynamodb", region_name=region)
    dynamodb.create_table(
        TableName=table_name,
        KeySchema=[{"AttributeName": "doc_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "doc_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    for index in range(items):
        dynamodb.put_item(TableName=table_name, Item={"doc_id": {"S": f"chunk#{index:04d}"}})


def _cluster_shared_bucket(region="us-east-2", *, project="acme"):
    """Create the always-on cluster-shared bucket and its SSM names; return its name."""
    bucket = f"{project}-global-clustersharedbucket"
    boto3.client("s3", region_name=region).create_bucket(
        Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": region}
    )
    ssm = boto3.client("ssm", region_name=region)
    for suffix, value in (("name", bucket), ("region", region)):
        ssm.put_parameter(
            Name=f"/{project}/cluster-shared-bucket/{suffix}", Value=value, Type="String"
        )
    return bucket


def _object_keys(bucket, region="us-east-2"):
    listing = boto3.client("s3", region_name=region).list_objects_v2(Bucket=bucket)
    return [entry["Key"] for entry in listing.get("Contents", [])]


class TestDeploymentTarget:
    """``gco vector`` reaches the deployment the CLI configuration names.

    The global stack publishes ``/<project>/vector-store-*`` in
    ``deployment_regions.global`` only. moto stands in for an ``acme``
    deployment whose global stack is in us-east-2, while the operator's
    default Region (``AWS_REGION``) is us-west-2, the regional Region. The
    CLI used to look up ``/gco/...`` in the default Region and report the
    deployed store as absent.
    """

    @pytest.fixture
    def acme_root(self, tmp_path, monkeypatch):
        root = tmp_path / "acme"
        root.mkdir()
        (root / "cdk.json").write_text(json.dumps(_ACME_CDK), encoding="utf-8")
        for name, value in {
            "AWS_ACCESS_KEY_ID": "testing",
            "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_SESSION_TOKEN": "testing",
            "AWS_DEFAULT_REGION": "us-west-2",
            "AWS_REGION": "us-west-2",
        }.items():
            monkeypatch.setenv(name, value)
        for name in ("GCO_PROJECT_NAME", "GCO_GLOBAL_REGION", "DYNAMODB_REGION", "GLOBAL_REGION"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.chdir(root)
        monkeypatch.setenv("HOME", str(root))  # no ~/.gco/config.yaml of the host
        with mock_aws():
            yield root

    def test_status_reads_the_cdk_json_project_in_the_global_region(self, acme_root):
        _vector_store(items=1)

        result = CliRunner().invoke(cli, ["vector", "status"])

        assert result.exit_code == 0, result.output
        status = json.loads(result.stdout)
        assert status["table_name"] == "acme-vector-store"
        assert status["index_name"] == "corpus-embedding-index"
        # The data client also defaults to the global Region (no table
        # exists in the operator's us-west-2 here).
        assert (status["region"], status["item_count"]) == ("us-east-2", 1)

    def test_region_option_retargets_only_the_data_client(self, acme_root):
        _vector_store(items=1)
        _vector_store("us-west-2", items=2, parameters=False)

        result = CliRunner().invoke(cli, ["vector", "status", "--region", "us-west-2"])

        assert result.exit_code == 0, result.output
        status = json.loads(result.stdout)
        # Names still come from the global Region's SSM parameters; the
        # replica's own item count proves which table was described.
        assert status["table_name"] == "acme-vector-store"
        assert (status["region"], status["item_count"]) == ("us-west-2", 2)

    def test_cli_environment_overrides_reach_the_client(self, acme_root, monkeypatch):
        _vector_store()
        _vector_store("eu-west-1", project="beta", items=3)
        monkeypatch.setenv("GCO_PROJECT_NAME", "beta")
        monkeypatch.setenv("GCO_GLOBAL_REGION", "eu-west-1")

        result = CliRunner().invoke(cli, ["vector", "status"])

        assert result.exit_code == 0, result.output
        status = json.loads(result.stdout)
        assert (status["table_name"], status["region"]) == ("beta-vector-store", "eu-west-1")

    @pytest.mark.parametrize("variable", ["DYNAMODB_REGION", "GLOBAL_REGION"])
    def test_store_region_variables_still_come_first(self, acme_root, monkeypatch, variable):
        # The convention every DynamoDB store in the tree shares
        # (gco/services/template_store.py) keeps precedence over the
        # configured global Region.
        _vector_store("ap-south-1")
        monkeypatch.setenv(variable, "ap-south-1")

        result = CliRunner().invoke(cli, ["vector", "status"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["region"] == "ap-south-1"

    def test_the_unavailable_hint_names_the_projects_global_stack(self, acme_root):
        # acme has no vector store: the lookup names acme's parameter and
        # the hint names the stack an acme checkout deploys.
        result = CliRunner().invoke(cli, ["vector", "status"])

        assert result.exit_code == 1
        assert "/acme/vector-store-table-name not found" in result.stderr
        assert "'gco stacks deploy acme-global'" in result.stderr

    def test_the_group_alone_loads_the_working_directory_configuration(self, acme_root):
        _vector_store()

        result = CliRunner().invoke(vector_group, ["status"])

        assert result.exit_code == 0, result.output
        status = json.loads(result.stdout)
        assert (status["table_name"], status["region"]) == ("acme-vector-store", "us-east-2")

    def test_a_client_built_without_a_deployment_keeps_the_environment_chain(self, acme_root):
        # Library callers that pass neither a project nor a global Region
        # (the Floci suite, the example harness) resolve as before:
        # GCO_PROJECT_NAME else gco, and AWS_REGION after the store variables.
        _vector_store("us-west-2", project="gco")

        status = VectorStoreClient().status()

        assert (status["table_name"], status["region"]) == ("gco-vector-store", "us-west-2")

    def test_an_explicit_deployment_beats_aws_region(self, acme_root):
        _vector_store()

        status = VectorStoreClient(project_name="acme", global_region="us-east-2").status()

        assert (status["table_name"], status["region"]) == ("acme-vector-store", "us-east-2")

    def test_ingest_uploads_under_the_deployed_corpus_prefix(self, acme_root):
        # acme's ingest Lambda watches acme-docs/, the corpus_prefix its global
        # stack was deployed with; the CLI used to upload under vector-corpus/,
        # where nothing ingests.
        _vector_store(settings={"corpus-prefix": "acme-docs/"})
        bucket = _cluster_shared_bucket()
        doc = acme_root / "notes.md"
        doc.write_text("# Notes\n\nA paragraph.", encoding="utf-8")

        result = CliRunner().invoke(cli, ["vector", "ingest", str(doc)])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"bucket": bucket, "uploaded": ["acme-docs/notes.md"]}
        assert _object_keys(bucket) == ["acme-docs/notes.md"]

    def test_search_embeds_with_the_deployed_model_and_width(self, acme_root, monkeypatch):
        # Titan V1 answers 1536 values and takes no width in the request: the
        # default model or 1024 would fail the client's width check.
        _vector_store(
            settings={"embedding-model-id": "amazon.titan-embed-text-v1", "dimensions": 1536}
        )
        bedrock = _FakeBedrock(dims=1536)
        dynamo = _FakeDynamo()
        monkeypatch.setattr(VectorStoreClient, "_get_bedrock_client", lambda self: bedrock)
        monkeypatch.setattr(VectorStoreClient, "_get_dynamodb_client", lambda self: dynamo)

        result = CliRunner().invoke(cli, ["vector", "search", "capacity blocks"])

        assert result.exit_code == 0, result.output
        assert bedrock.model_ids == ["amazon.titan-embed-text-v1"]
        assert bedrock.bodies == [{"inputText": "capacity blocks"}]
        (request,) = dynamo.search_requests
        assert request["TableName"] == "acme-vector-store"
        assert len(request["SearchVector"]) == 1536

    def test_a_global_stack_without_the_settings_gets_the_defaults_and_a_warning(self, acme_root):
        _vector_store()  # the names only, as an earlier release publishes them
        bucket = _cluster_shared_bucket()
        doc = acme_root / "notes.md"
        doc.write_text("text", encoding="utf-8")

        result = CliRunner().invoke(cli, ["vector", "ingest", str(doc)])

        assert result.exit_code == 0, result.output
        assert _object_keys(bucket) == [f"{DEFAULT_CORPUS_PREFIX}notes.md"]
        assert "/acme/vector-store-corpus-prefix not found" in result.stderr
        assert "Deploy the global stack" in result.stderr

    def test_ingest_without_a_vector_store_uploads_nothing(self, acme_root):
        # The cluster-shared bucket is always on; with no vector store nothing
        # would ever ingest the files.
        bucket = _cluster_shared_bucket()
        doc = acme_root / "notes.md"
        doc.write_text("text", encoding="utf-8")

        result = CliRunner().invoke(cli, ["vector", "ingest", str(doc)])

        assert result.exit_code == 1
        assert "/acme/vector-store-table-name not found" in result.stderr
        assert "'gco stacks deploy acme-global'" in result.stderr
        assert _object_keys(bucket) == []


class TestDefaultsAgreeWithCdkJson:
    def test_client_defaults_mirror_the_vector_store_block(self):
        # The cdk.json block drives the deployed index and ingest
        # pipeline; these defaults drive the query vectors sent to it.
        # dimensions and embedding_model_id are one-way doors, so the two
        # must never drift apart silently.
        payload = json.loads((PROJECT_ROOT / "cdk.json").read_text(encoding="utf-8"))
        block = payload["context"]["vector_store"]

        assert block["dimensions"] == DEFAULT_DIMENSIONS
        assert block["embedding_model_id"] == DEFAULT_EMBEDDING_MODEL_ID
        assert block["corpus_prefix"] == DEFAULT_CORPUS_PREFIX


class TestDemoCorpus:
    def test_demo_corpus_is_the_checkouts_docs(self, monkeypatch):
        monkeypatch.chdir(PROJECT_ROOT)
        paths = demo_corpus_paths()
        assert paths, "a source checkout always carries docs/*.md"
        assert all(path.suffix == ".md" for path in paths)
        assert paths == sorted(paths)
        assert all(path.parent == PROJECT_ROOT / "docs" for path in paths)

    def test_demo_corpus_uses_checkout_cwd_when_module_is_installed(self, monkeypatch):
        monkeypatch.chdir(PROJECT_ROOT)
        monkeypatch.setattr(
            vector_store_module,
            "__file__",
            "/venv/lib/python3.14/site-packages/cli/vector_store.py",
        )

        paths = demo_corpus_paths()

        assert paths
        assert all(path.parent == PROJECT_ROOT / "docs" for path in paths)

    def test_demo_corpus_rejects_unrelated_git_checkout(self, monkeypatch, tmp_path):
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "demo.md").write_text("demo", encoding="utf-8")
        for marker in ("cdk.json", "app.py"):
            (tmp_path / marker).touch()
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "not-gco"\n', encoding="utf-8")
        subprocess.run(
            ["git", "init", "--quiet"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )
        monkeypatch.chdir(tmp_path)

        with pytest.raises(VectorStoreError, match="run from a GCO source checkout"):
            demo_corpus_paths()

    @pytest.mark.parametrize(
        "metadata",
        [
            pytest.param(b'project = "gco-cli"\n', id="project-not-table"),
            pytest.param(b"\xff", id="non-utf8"),
        ],
    )
    def test_demo_corpus_rejects_invalid_project_metadata(self, monkeypatch, tmp_path, metadata):
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir()
        (docs_dir / "demo.md").write_text("demo", encoding="utf-8")
        for marker in ("cdk.json", "app.py"):
            (tmp_path / marker).touch()
        (tmp_path / "pyproject.toml").write_bytes(metadata)
        subprocess.run(
            ["git", "init", "--quiet"],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )
        monkeypatch.chdir(tmp_path)

        with pytest.raises(VectorStoreError, match="run from a GCO source checkout"):
            demo_corpus_paths()

    def test_demo_corpus_rejects_symlink_escape(self, monkeypatch, tmp_path):
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "external.md").write_text("external", encoding="utf-8")
        (checkout / "docs").symlink_to(outside, target_is_directory=True)
        for marker in ("cdk.json", "app.py"):
            (checkout / marker).touch()
        (checkout / "pyproject.toml").write_text('[project]\nname = "gco-cli"\n', encoding="utf-8")
        subprocess.run(
            ["git", "init", "--quiet"],
            cwd=checkout,
            capture_output=True,
            check=True,
        )
        monkeypatch.chdir(checkout)

        with pytest.raises(VectorStoreError, match=r"regular docs/.* files inside"):
            demo_corpus_paths()


class TestTitanContractAcrossImplementations:
    """Query and corpus vectors must share one request shape.

    Three implementations build Titan embedding request bodies: mission
    memory's ``embed_text`` (gco_mcp), the ingest Lambda, and this CLI.
    A drift between the CLI and the Lambda would make query vectors
    subtly incomparable to the stored corpus, so the contract is pinned
    here across all three.
    """

    @pytest.mark.parametrize(
        "model_id",
        [
            pytest.param("amazon.titan-embed-text-v2:0", id="v2-family-carries-dimensions"),
            pytest.param("amazon.titan-embed-text-v1", id="v1-family-gets-bare-body"),
        ],
    )
    def test_cli_and_ingest_lambda_build_identical_bodies(self, model_id):
        from tests._lambda_imports import load_lambda_module

        ingest_handler = load_lambda_module("vector-ingest")

        cli_body = vector_store_module._embedding_request_body("query", model_id, 1024)
        lambda_body = ingest_handler._embedding_request_body("query", model_id, 1024)

        assert json.loads(cli_body) == json.loads(lambda_body)

    def test_mission_memory_embedder_sends_the_same_v2_body(self, monkeypatch):

        from gco_mcp.mission import embeddings as embeddings_module

        captured = {}

        class _CapturingClient:
            def invoke_model(self, modelId, body, contentType, accept):
                captured["body"] = json.loads(body)
                return {"body": io.BytesIO(json.dumps({"embedding": [0.0] * 1024}).encode())}

        monkeypatch.setattr(embeddings_module, "_build_client", lambda: _CapturingClient())
        embeddings_module.embed_text(
            "query", model_id="amazon.titan-embed-text-v2:0", dimensions=1024
        )

        cli_body = vector_store_module._embedding_request_body(
            "query", "amazon.titan-embed-text-v2:0", 1024
        )
        assert captured["body"] == json.loads(cli_body)


class TestVectorCommands:
    def _invoke(self, *args):
        return CliRunner().invoke(cli, ["vector", *args])

    def test_status_json(self, monkeypatch):
        fake_status = {
            "table_name": "gco-vector-store",
            "index_name": "corpus-embedding-index",
            "region": "us-east-2",
            "table_status": "ACTIVE",
            "item_count": 3,
            "index_status": "ACTIVE",
            "replicas": [{"region": "us-east-2", "status": "ACTIVE"}],
        }

        class _Fake:
            def __init__(self, **kwargs):
                pass

            def status(self):
                return fake_status

        monkeypatch.setattr("cli.vector_store.VectorStoreClient", _Fake)
        result = self._invoke("status")

        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == fake_status

    def test_status_unavailable_exits_one_with_hint(self, monkeypatch):
        class _Fake:
            def __init__(self, **kwargs):
                pass

            def status(self):
                raise VectorStoreUnavailableError("SSM parameter not found")

        monkeypatch.setattr("cli.vector_store.VectorStoreClient", _Fake)
        result = self._invoke("status")

        assert result.exit_code == 1
        assert "vector_store.enabled" in result.output
        assert "vector_store_unavailable" in result.output

    def test_search_forwards_options_and_renders_table(self, monkeypatch):
        captured = {}

        class _Fake:
            def __init__(self, **kwargs):
                captured["init"] = kwargs

            def search(self, query, top_k, source):
                captured["search"] = (query, top_k, source)
                return [
                    {
                        "doc_id": "abc#0000",
                        "text": "some text",
                        "source": "vector-corpus/a.md",
                        "chunk_index": 0,
                        "score": 0.125,
                    }
                ]

        monkeypatch.setattr("cli.vector_store.VectorStoreClient", _Fake)
        result = self._invoke(
            "search",
            "how do capacity blocks work",
            "--top-k",
            "2",
            "--source",
            "vector-corpus/a.md",
            "--region",
            "us-east-1",
            "--output",
            "table",
        )

        assert result.exit_code == 0, result.output
        # The deployment's identity only: the client reads the corpus prefix,
        # model and width that deployment publishes, not this checkout's.
        assert set(captured["init"]) == {"project_name", "global_region", "query_region"}
        assert captured["init"]["query_region"] == "us-east-1"
        assert captured["search"] == ("how do capacity blocks work", 2, "vector-corpus/a.md")
        assert "0.125" in result.output
        assert "vector-corpus/a.md" in result.output

    def test_search_json_envelope(self, monkeypatch):
        class _Fake:
            def __init__(self, **kwargs):
                pass

            def search(self, query, top_k, source):
                return []

        monkeypatch.setattr("cli.vector_store.VectorStoreClient", _Fake)
        result = self._invoke("search", "anything")

        assert result.exit_code == 0
        assert json.loads(result.output) == {"results": []}

    @pytest.mark.parametrize("bad", ["0", str(SEARCH_VECTORS_MAX_TOP_K + 1)])
    def test_search_top_k_outside_the_range_is_a_usage_error(self, bad, monkeypatch):
        """Refused before the client is built, so no AWS call is made."""

        class _Unbuilt:
            def __init__(self, **kwargs):
                pytest.fail("the command must not build a client for a count it refuses")

        monkeypatch.setattr("cli.vector_store.VectorStoreClient", _Unbuilt)
        result = self._invoke("search", "anything", "--top-k", bad)
        assert result.exit_code == 2, result.output
        assert f"Invalid value for '--top-k': {bad} is not in the range 1<=x<=100." in (
            result.output
        )

    def test_search_top_k_goes_up_to_the_limit(self, monkeypatch):
        captured = {}

        class _Fake:
            def __init__(self, **kwargs):
                pass

            def search(self, query, top_k, source):
                captured["top_k"] = top_k
                return []

        monkeypatch.setattr("cli.vector_store.VectorStoreClient", _Fake)
        result = self._invoke("search", "anything", "--top-k", str(SEARCH_VECTORS_MAX_TOP_K))
        assert result.exit_code == 0, result.output
        assert captured == {"top_k": 100}

    def test_ingest_requires_files_or_demo(self):
        result = self._invoke("ingest")
        assert result.exit_code == 2
        assert "vector_ingest_invalid_args" in result.output

    def test_ingest_rejects_demo_with_files(self, tmp_path):
        doc = tmp_path / "a.md"
        doc.write_text("x")
        result = self._invoke("ingest", str(doc), "--demo")
        assert result.exit_code == 2
        assert "--demo takes no FILES" in result.output

    def test_ingest_uploads_and_reports(self, tmp_path, monkeypatch):
        doc = tmp_path / "a.md"
        doc.write_text("# T\n\nbody")
        captured = {}

        class _Fake:
            def __init__(self, **kwargs):
                pass

            def ingest(self, paths, wait_timeout_seconds):
                captured["paths"] = paths
                captured["wait"] = wait_timeout_seconds
                return {"bucket": "b", "uploaded": ["vector-corpus/a.md"]}

        monkeypatch.setattr("cli.vector_store.VectorStoreClient", _Fake)
        result = self._invoke("ingest", str(doc))

        assert result.exit_code == 0, result.output
        assert captured["paths"] == [doc]
        assert captured["wait"] == 0
        assert json.loads(result.output)["uploaded"] == ["vector-corpus/a.md"]

    def test_ingest_refuses_files_sharing_a_name_without_calling_aws(self, tmp_path):
        first = tmp_path / "a" / "notes.txt"
        second = tmp_path / "b" / "notes.txt"
        for path in (first, second):
            path.parent.mkdir()
            path.write_text("text")

        result = self._invoke("ingest", str(first), str(second))

        assert result.exit_code == 1
        envelope = json.loads(result.stderr.strip().splitlines()[-1])
        assert envelope["code"] == "vector_ingest_failed"
        assert (
            "would both upload as notes.txt under the corpus prefix"
            in (envelope["details"]["message"])
        )

    def test_ingest_wait_flag_blocks_and_a_timeout_fails(self, tmp_path, monkeypatch):
        doc = tmp_path / "a.md"
        doc.write_text("x")
        captured = {}

        class _Fake:
            def __init__(self, **kwargs):
                pass

            def ingest(self, paths, wait_timeout_seconds):
                captured["wait"] = wait_timeout_seconds
                return {
                    "bucket": "b",
                    "uploaded": ["vector-corpus/a.md"],
                    "chunks_by_source": {"vector-corpus/a.md": 0},
                    "timed_out": True,
                }

        monkeypatch.setattr("cli.vector_store.VectorStoreClient", _Fake)
        result = self._invoke("ingest", str(doc), "--wait")

        assert captured["wait"] == 300
        assert result.exit_code == 1
