"""Tests for the S3-triggered vector-store ingest Lambda
(`lambda/vector-ingest/handler.py`) via `load_lambda_module` with stubbed
clients: the deterministic ~2000-char paragraph chunker (packing, hard-split,
CRLF, title extraction), the pre-chunked `.jsonl` path and its per-line
validation, the Titan request contract (`dimensions` key by model family) and
vector-width fail-closed check, and the handler's event walk — URL-decoded
keys, prefix guard, suffix routing, per-object isolation with batch-level
re-raise, provenance-laden item shapes with deterministic `doc_id`s, and env
fail-closed; and the per-object limits that keep an invocation inside its
timeout (an object over the byte limit refused unread and closed, one over 500
chunks refused before any Bedrock call, 500 accepted, and no chunk started with
under 30 s left, each a `too_large` or `out_of_time` failure in the summary
line that is still logged).

Tests for lambda/vector-ingest/handler.py — the S3-triggered write half of the
opt-in vector store. Loaded via load_lambda_module so the module name cannot
collide with other Lambdas' handlers; the three lazily built boto3 clients are
replaced by presetting the module globals, so no test touches the network.
"""

import hashlib
import io
import json
import logging
import re

import pytest

from tests._lambda_imports import load_lambda_module

_TABLE = "gco-vector-store"
_MODEL = "amazon.titan-embed-text-v2:0"
_DIMS = 4
_PREFIX = "vector-corpus/"


class _FakeS3:
    def __init__(self, objects):
        self.objects = objects
        self.calls = []
        self.bodies = []

    def get_object(self, Bucket, Key):
        self.calls.append((Bucket, Key))
        self.bodies.append(io.BytesIO(self.objects[Key]))
        return {"Body": self.bodies[-1], "ContentLength": len(self.objects[Key])}


class _FakeDynamo:
    def __init__(self):
        self.items = []

    def put_item(self, TableName, Item):
        self.items.append((TableName, Item))


class _FakeBedrock:
    """Deterministic embedder: vector derived from the text's digest."""

    def __init__(self, dims=_DIMS, fail_marker=None):
        self.dims = dims
        self.fail_marker = fail_marker
        self.bodies = []

    def invoke_model(self, modelId, body, contentType, accept):
        self.bodies.append(json.loads(body))
        text = self.bodies[-1]["inputText"]
        if self.fail_marker and self.fail_marker in text:
            raise RuntimeError(f"synthetic embedding failure for {self.fail_marker!r}")
        digest = hashlib.sha256(text.encode()).digest()
        vector = [digest[i] / 255.0 for i in range(self.dims)]
        return {"body": io.BytesIO(json.dumps({"embedding": vector}).encode())}


@pytest.fixture
def handler(monkeypatch):
    module = load_lambda_module("vector-ingest")
    monkeypatch.setenv("VECTOR_STORE_TABLE_NAME", _TABLE)
    monkeypatch.setenv("EMBEDDING_MODEL_ID", _MODEL)
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", str(_DIMS))
    monkeypatch.setenv("CORPUS_PREFIX", _PREFIX)
    return module


def _wire(handler, *, objects, bedrock=None):
    """Preset the module's client globals; returns (s3, dynamo, bedrock)."""
    fakes = (_FakeS3(objects), _FakeDynamo(), bedrock or _FakeBedrock())
    handler._s3_client, handler._dynamodb_client, handler._bedrock_client = fakes
    return fakes


def _event(*keys, bucket="shared-bucket"):
    return {
        "Records": [{"s3": {"bucket": {"name": bucket}, "object": {"key": key}}} for key in keys]
    }


class TestChunker:
    def test_packs_paragraphs_up_to_the_ceiling(self, handler):
        text = "para one\n\npara two\n\npara three"
        assert handler.chunk_text(text, max_chars=25) == [
            "para one\n\npara two",
            "para three",
        ]

    def test_hard_splits_an_oversized_paragraph(self, handler):
        text = "a" * 4500
        chunks = handler.chunk_text(text)
        assert [len(c) for c in chunks] == [2000, 2000, 500]

    def test_is_deterministic_and_normalizes_crlf(self, handler):
        text = "one\r\n\r\ntwo"
        assert handler.chunk_text(text) == handler.chunk_text(text) == ["one\n\ntwo"]

    def test_empty_and_whitespace_only_input_yields_nothing(self, handler):
        assert handler.chunk_text("") == []
        assert handler.chunk_text("  \n\n   \n\n") == []

    def test_title_from_leading_markdown_heading_only(self, handler):
        assert handler._first_markdown_title("## Corpus Guide\n\nBody") == "Corpus Guide"
        assert handler._first_markdown_title("\n\n# Late Start\ntext") == "Late Start"
        assert handler._first_markdown_title("prose first\n# not a title") is None
        assert handler._first_markdown_title("#\nempty heading") is None


class TestJsonlPath:
    def test_parses_records_and_skips_blank_lines(self, handler):
        text = '{"text": "alpha"}\n\n{"text": "beta", "title": " T "}\n'
        records = handler._records_from_jsonl_object("k.jsonl", text)
        assert records == [
            {"text": "alpha", "chunk_index": 0},
            {"text": "beta", "chunk_index": 1, "title": "T"},
        ]

    @pytest.mark.parametrize(
        ("line", "message"),
        [
            ("{not json", "not valid JSON"),
            ('["array"]', "must be a JSON object"),
            ('{"title": "no text"}', "non-empty string 'text'"),
            ('{"text": "   "}', "non-empty string 'text'"),
            ('{"text": "' + "x" * 2001 + '"}', "exceeds 2000 characters"),
        ],
    )
    def test_malformed_line_fails_the_object_with_line_number(self, handler, line, message):
        with pytest.raises(ValueError, match="line 2") as exc_info:
            handler._records_from_jsonl_object("k.jsonl", '{"text": "ok"}\n' + line)
        assert message in str(exc_info.value)


class TestEmbeddingContract:
    def test_v2_family_gets_the_dimensions_key(self, handler):
        body = json.loads(handler._embedding_request_body("hi", _MODEL, _DIMS))
        assert body == {"inputText": "hi", "dimensions": _DIMS}

    def test_other_families_get_the_bare_body(self, handler):
        body = json.loads(
            handler._embedding_request_body("hi", "amazon.titan-embed-text-v1", _DIMS)
        )
        assert body == {"inputText": "hi"}

    def test_width_mismatch_is_a_hard_error_with_remediation(self, handler):
        handler._bedrock_client = _FakeBedrock(dims=3)
        with pytest.raises(ValueError, match="does not match the configured index width"):
            handler.embed_chunk("hello", _MODEL, _DIMS)

    def test_vectorless_response_is_a_hard_error(self, handler):
        class _NoVector:
            def invoke_model(self, **_):
                return {"body": io.BytesIO(b'{"unexpected": true}')}

        handler._bedrock_client = _NoVector()
        with pytest.raises(ValueError, match="carried no vector"):
            handler.embed_chunk("hello", _MODEL, _DIMS)


class TestLambdaHandler:
    def test_ingests_a_markdown_object_with_full_provenance(self, handler):
        key = f"{_PREFIX}guides/intro doc.md"
        content = "# Intro Guide\n\nFirst paragraph.\n\nSecond paragraph."
        _, dynamo, bedrock = _wire(handler, objects={key: content.encode()})

        # S3 event keys arrive URL-encoded: '+' for spaces.
        summary = handler.lambda_handler(_event("vector-corpus/guides/intro+doc.md"), context=None)

        assert summary["ingested_objects"] == 1
        assert summary["ingested_chunks"] == 1
        assert summary["failures"] == []
        ((table, item),) = dynamo.items
        assert table == _TABLE
        expected_digest = hashlib.sha256(key.encode()).hexdigest()[:16]
        assert item["doc_id"] == {"S": f"{expected_digest}#0000"}
        assert item["source"] == {"S": key}
        assert item["chunk_index"] == {"N": "0"}
        assert item["title"] == {"S": "Intro Guide"}
        assert item["embedding_model_id"] == {"S": _MODEL}
        assert item["content_sha256"] == {"S": hashlib.sha256(content.encode()).hexdigest()}
        assert "ingested_at" in item
        vector = item["embedding"]["L"]
        assert len(vector) == _DIMS
        assert all(set(component) == {"N"} for component in vector)
        # The Titan contract carried the configured width for the V2 family.
        assert bedrock.bodies[0]["dimensions"] == _DIMS

    def test_multi_chunk_objects_get_sequential_padded_doc_ids(self, handler):
        key = f"{_PREFIX}big.txt"
        content = ("y" * 1500 + "\n\n") * 3
        _, dynamo, _ = _wire(handler, objects={key: content.encode()})

        summary = handler.lambda_handler(_event(key), context=None)

        assert summary["ingested_chunks"] == 3
        suffixes = [item["doc_id"]["S"].split("#")[1] for _, item in dynamo.items]
        assert suffixes == ["0000", "0001", "0002"]
        indexes = [item["chunk_index"]["N"] for _, item in dynamo.items]
        assert indexes == ["0", "1", "2"]

    def test_jsonl_objects_use_the_prechunked_path(self, handler):
        key = f"{_PREFIX}records.jsonl"
        content = '{"text": "alpha", "title": "A"}\n{"text": "beta"}\n'
        _, dynamo, _ = _wire(handler, objects={key: content.encode()})

        summary = handler.lambda_handler(_event(key), context=None)

        assert summary["ingested_chunks"] == 2
        first_item = dynamo.items[0][1]
        second_item = dynamo.items[1][1]
        assert first_item["title"] == {"S": "A"}
        assert "title" not in second_item

    def test_prefix_guard_skips_outside_objects_without_reads(self, handler):
        s3, dynamo, _ = _wire(handler, objects={})

        summary = handler.lambda_handler(_event("elsewhere/file.md"), context=None)

        assert summary["ingested_objects"] == 0
        assert summary["skipped"] == [
            {"key": "elsewhere/file.md", "status": "skipped_outside_prefix", "chunks": 0}
        ]
        assert s3.calls == []
        assert dynamo.items == []

    def test_folder_markers_and_unsupported_suffixes_are_skipped(self, handler):
        s3, dynamo, _ = _wire(handler, objects={})

        summary = handler.lambda_handler(
            _event(f"{_PREFIX}subdir/", f"{_PREFIX}image.png"), context=None
        )

        statuses = [entry["status"] for entry in summary["skipped"]]
        assert statuses == ["skipped_folder_marker", "skipped_unsupported_suffix"]
        assert s3.calls == []
        assert dynamo.items == []

    def test_per_object_isolation_processes_the_batch_then_raises(self, handler):
        good_key = f"{_PREFIX}good.txt"
        bad_key = f"{_PREFIX}bad.txt"
        _, dynamo, _ = _wire(
            handler,
            objects={good_key: b"fine text", bad_key: b"poison text"},
            bedrock=_FakeBedrock(fail_marker="poison"),
        )

        with pytest.raises(RuntimeError, match="1 object"):
            handler.lambda_handler(_event(bad_key, good_key), context=None)

        # The failure did not block the second object.
        ((_, item),) = dynamo.items
        assert item["source"] == {"S": good_key}

    def test_undecodable_object_fails_that_object_only(self, handler):
        key = f"{_PREFIX}binary.md"
        _, dynamo, _ = _wire(handler, objects={key: b"\xff\xfe\x01"})

        with pytest.raises(RuntimeError, match=re.escape("binary.md")):
            handler.lambda_handler(_event(key), context=None)
        assert dynamo.items == []

    def test_malformed_record_counts_as_a_failure(self, handler):
        _wire(handler, objects={})

        with pytest.raises(RuntimeError, match="1 object"):
            handler.lambda_handler({"Records": [{"s3": {"bucket": {}}}]}, context=None)

    def test_empty_document_reports_empty_not_failure(self, handler):
        key = f"{_PREFIX}empty.txt"
        _, dynamo, _ = _wire(handler, objects={key: b"   \n\n  "})

        summary = handler.lambda_handler(_event(key), context=None)

        assert summary["ingested_objects"] == 0
        assert summary["failures"] == []
        assert dynamo.items == []

    def test_missing_environment_fails_closed(self, handler, monkeypatch):
        monkeypatch.delenv("CORPUS_PREFIX")
        with pytest.raises(RuntimeError, match="CORPUS_PREFIX"):
            handler.lambda_handler(_event(f"{_PREFIX}a.md"), context=None)


class _Context:
    """A Lambda context whose remaining time is read off a list, one per call."""

    def __init__(self, *remaining_ms):
        self.remaining = list(remaining_ms)

    def get_remaining_time_in_millis(self):
        return self.remaining.pop(0)


def _summary_line(caplog):
    (line,) = [r.getMessage() for r in caplog.records if "vector-ingest summary" in r.getMessage()]
    return json.loads(line)


class TestObjectLimits:
    """Documents that cannot finish inside the 5-minute timeout.

    Before, nothing bounded an object: one Bedrock call and one PutItem per
    chunk ran until Lambda killed the invocation, the summary line was never
    logged, and both async retries started again from chunk 0.
    """

    def test_an_object_over_the_byte_limit_is_refused_unread(self, handler, monkeypatch, caplog):
        monkeypatch.setattr(handler, "MAX_OBJECT_BYTES", 8)
        key = f"{_PREFIX}big.md"
        s3, dynamo, bedrock = _wire(handler, objects={key: b"123456789"})

        with caplog.at_level(logging.INFO), pytest.raises(RuntimeError, match="1 object"):
            handler.lambda_handler(_event(key), context=None)

        (failure,) = _summary_line(caplog)["failures"]
        assert failure["status"] == "too_large"
        assert "is 9 bytes, over the 8-byte limit; split it" in failure["error"]
        assert s3.bodies[0].closed
        assert bedrock.bodies == []
        assert dynamo.items == []

    def test_a_document_over_the_chunk_limit_is_refused_before_bedrock(self, handler, caplog):
        key = f"{_PREFIX}records.jsonl"
        lines = "".join(f'{{"text": "record {index}"}}\n' for index in range(501))
        _, dynamo, bedrock = _wire(handler, objects={key: lines.encode()})

        with (
            caplog.at_level(logging.INFO),
            pytest.raises(RuntimeError, match=re.escape("records.jsonl")),
        ):
            handler.lambda_handler(_event(key), context=None)

        (failure,) = _summary_line(caplog)["failures"]
        assert failure["status"] == "too_large"
        assert "501 chunks, over the 500-chunk limit" in failure["error"]
        assert bedrock.bodies == []
        assert dynamo.items == []

    def test_a_document_at_the_chunk_limit_is_ingested(self, handler):
        key = f"{_PREFIX}records.jsonl"
        lines = "".join(f'{{"text": "record {index}"}}\n' for index in range(500))
        _, dynamo, _ = _wire(handler, objects={key: lines.encode()})

        summary = handler.lambda_handler(_event(key), context=_Context(*[60_000] * 500))

        assert summary["ingested_chunks"] == 500
        assert len(dynamo.items) == 500

    def test_stops_before_the_timeout_and_still_logs_the_summary(self, handler, caplog):
        key = f"{_PREFIX}long.txt"
        content = ("y" * 1500 + "\n\n") * 3
        _, dynamo, bedrock = _wire(handler, objects={key: content.encode()})
        context = _Context(60_000, 31_000, 29_999)

        with (
            caplog.at_level(logging.INFO),
            pytest.raises(RuntimeError, match=re.escape("long.txt")),
        ):
            handler.lambda_handler(_event(key), context=context)

        (failure,) = _summary_line(caplog)["failures"]
        assert failure["status"] == "out_of_time"
        assert (
            "stopped after 2 of 3 chunks with 29999 ms of the invocation left" in (failure["error"])
        )
        assert len(bedrock.bodies) == 2
        assert len(dynamo.items) == 2


class TestLazyClients:
    """The three boto3 clients are built on first use and then reused."""

    @pytest.mark.parametrize(
        ("getter", "attribute", "service"),
        [
            ("_get_s3_client", "_s3_client", "s3"),
            ("_get_dynamodb_client", "_dynamodb_client", "dynamodb"),
            ("_get_bedrock_client", "_bedrock_client", "bedrock-runtime"),
        ],
    )
    def test_builds_once_and_caches(self, handler, monkeypatch, getter, attribute, service):
        built = []

        def fake_client(name):
            built.append(name)
            return object()

        monkeypatch.setattr(handler.boto3, "client", fake_client)
        setattr(handler, attribute, None)

        first = getattr(handler, getter)()
        second = getattr(handler, getter)()

        assert first is second
        assert built == [service]


def test_the_documented_ingest_limits_are_the_handlers(handler):
    """docs/CUSTOMIZATION.md and docs/CLI.md state these numbers to users."""
    from pathlib import Path

    docs = Path(__file__).resolve().parents[1] / "docs"
    customization = (docs / "CUSTOMIZATION.md").read_text(encoding="utf-8")
    cli = (docs / "CLI.md").read_text(encoding="utf-8")
    assert handler.MAX_OBJECT_BYTES == 4 * 1024 * 1024
    assert handler.MAX_CHUNKS_PER_OBJECT == 500
    assert handler.MAX_CHUNK_CHARS == 2000
    assert handler.TIME_RESERVE_MS == 30_000
    for row in (
        "| Object size (`MAX_OBJECT_BYTES`) | 4 MiB (4,194,304 bytes) |",
        "| Chunks (`MAX_CHUNKS_PER_OBJECT`) | 500 |",
        "| Chunk size (`MAX_CHUNK_CHARS`) | 2,000 characters |",
        "| Time left before a chunk (`TIME_RESERVE_MS`) | 30 s of the 5-minute invocation |",
    ):
        assert row in customization, row
    assert "refuses an object over 4 MiB, or one that makes more\nthan 500 chunks" in cli
