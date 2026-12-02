"""Upstream-facing behavior of the Mooncake PD proxy program. Handler coverage
for the Mooncake PD proxy program (`gco/services/mooncake_pd_proxy.py`):
prefill priming, decode streaming, the admin path, request dispatch, and the
health endpoints.

The request-shaping helpers are pinned elsewhere; these checks drive the parts
of the proxy that talk to the prefill and decode Services and answer the admin
and health surfaces. Every test mocks the module-level outbound HTTP client and
the URL / key globals through monkeypatch so the restore is automatic and no
state leaks across xdist workers, and no real network is ever touched. The
suite also pins explicit health handling, GET passthrough, query preservation,
and rejection of valid JSON values that are not request objects.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect

import gco.services.mooncake_pd_proxy as proxy


class _FakeStreamResponse:
    """Stand-in for the streamed httpx response a request's client sends back.

    Exposes what _stream_decode consumes: an async aiter_raw chunk source, an
    async aclose that records that it ran, plus the library's own headers type
    and a status_code for the relayed StreamingResponse.
    """

    def __init__(
        self,
        chunks: list[bytes],
        *,
        content_type: str | None = "application/json",
        status_code: int = 200,
        headers: dict[str, str] | list[tuple[bytes, bytes]] | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self._chunks = chunks
        raw = list(headers.items()) if isinstance(headers, dict) else list(headers or [])
        if content_type is not None:
            raw.insert(0, ("content-type", content_type))
        self.headers = proxy.httpx.Headers(raw)
        self.status_code = status_code
        self.iterated = False
        self.closed = False
        self._close_error = close_error

    async def aiter_raw(self):
        self.iterated = True
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


def _fake_request(
    path: str,
    *,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    query: str = "",
):
    """A minimal stand-in for the Starlette Request the handlers read from."""

    async def _body() -> bytes:
        return body

    return SimpleNamespace(
        url=SimpleNamespace(path=path, query=query),
        headers=Headers(headers=headers or {}),
        body=_body,
    )


def _install_client(monkeypatch, client: MagicMock) -> MagicMock:
    """Hand ``client`` to every upstream call as its per-call client."""
    client.aclose = AsyncMock()
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(proxy, "_new_client", factory)
    return factory


async def _drive(coro):
    """Await a handler returning a StreamingResponse and drain its body."""
    response = await coro
    chunks = [chunk async for chunk in response.body_iterator]
    return response, chunks


def test_prime_prefill_returns_empty_without_prefill_url(monkeypatch) -> None:
    """With no prefill backend configured, priming is skipped and returns empty."""
    client = MagicMock()
    client.post = AsyncMock()
    monkeypatch.setattr(proxy, "PREFILL_URL", "")
    _install_client(monkeypatch, client)

    result = asyncio.run(proxy._prime_prefill("/v1/completions", {"prompt": "hi"}))

    assert result == {}
    client.post.assert_not_called()


def test_prime_prefill_returns_transfer_params_on_success(monkeypatch) -> None:
    """A successful prime relays the connector-supplied kv_transfer_params."""
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"kv_transfer_params": {"remote_block_ids": [1, 2]}}
    client = MagicMock()
    client.post = AsyncMock(return_value=resp)
    monkeypatch.setattr(proxy, "PREFILL_URL", "http://ep-prefill:8000")
    _install_client(monkeypatch, client)

    result = asyncio.run(proxy._prime_prefill("/v1/completions", {"prompt": "hi"}))

    assert result == {"remote_block_ids": [1, 2]}
    client.post.assert_awaited_once()


def test_prime_prefill_returns_empty_when_response_has_no_params(monkeypatch) -> None:
    """A prime that returns no transfer params degrades to empty (decode self-serves)."""
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"choices": []}
    client = MagicMock()
    client.post = AsyncMock(return_value=resp)
    monkeypatch.setattr(proxy, "PREFILL_URL", "http://ep-prefill:8000")
    _install_client(monkeypatch, client)

    result = asyncio.run(proxy._prime_prefill("/v1/completions", {"prompt": "hi"}))

    assert result == {}


def test_prime_prefill_swallows_errors_and_returns_empty(monkeypatch) -> None:
    """Priming is best-effort: any upstream error is logged and yields empty."""
    client = MagicMock()
    client.post = AsyncMock(side_effect=RuntimeError("prefill exploded"))
    monkeypatch.setattr(proxy, "PREFILL_URL", "http://ep-prefill:8000")
    _install_client(monkeypatch, client)

    result = asyncio.run(proxy._prime_prefill("/v1/completions", {"prompt": "hi"}))

    assert result == {}


def test_stream_decode_rejects_when_no_decode_backend(monkeypatch, caplog) -> None:
    """A connect failure (no Ready decode endpoint) becomes a stable, logged 503."""
    client = MagicMock()
    client.build_request = MagicMock(return_value="REQ")
    # Raised from the HTTP library the program actually loaded (httpx2 here,
    # the image's httpx in the pod), which is the class it catches.
    client.send = AsyncMock(side_effect=proxy.httpx.ConnectError("no route to decode"))
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    monkeypatch.setattr(proxy, "NO_DECODE_STATUS", 503)
    monkeypatch.setattr(proxy, "NO_DECODE_MESSAGE", "no available decode backend")
    _install_client(monkeypatch, client)

    with caplog.at_level(logging.WARNING, logger="mooncake-pd-proxy"):
        response = asyncio.run(proxy._stream_decode("POST", "/v1/completions", {"stream": True}))

    assert isinstance(response, proxy.JSONResponse)
    assert response.status_code == 503
    payload = json.loads(response.body)
    assert payload["error"]["type"] == "no_decode_backend"
    assert payload["error"]["message"] == "no available decode backend"
    assert "decode backend unreachable: no route to decode" in caplog.text
    # The failed call's own client is released before the answer goes out.
    client.aclose.assert_awaited_once_with()


@pytest.mark.parametrize(
    ("error", "status", "error_type", "logged"),
    [
        # An empty Service can drop the SYN instead of refusing it, so no
        # Ready decode pod also shows up as a connect timeout.
        (proxy.httpx.ConnectTimeout("timed out"), 503, "no_decode_backend", "unreachable"),
        (proxy.httpx.ReadTimeout("slow"), 504, "decode_timeout", "timed out"),
        (proxy.httpx.PoolTimeout("busy"), 504, "decode_timeout", "timed out"),
        (proxy.httpx.RemoteProtocolError("closed"), 502, "decode_unavailable", "failed"),
        (proxy.httpx.ReadError("reset"), 502, "decode_unavailable", "failed"),
    ],
    ids=["connect-timeout", "read-timeout", "pool-timeout", "protocol-error", "read-error"],
)
def test_stream_decode_maps_transport_failures_like_the_inference_proxy(
    monkeypatch, caplog, error, status, error_type, logged
) -> None:
    """Connection failures answer 503, timeouts 504, other transport errors 502."""
    client = MagicMock()
    client.build_request = MagicMock(return_value="REQ")
    client.send = AsyncMock(side_effect=error)
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    _install_client(monkeypatch, client)

    with caplog.at_level(logging.WARNING, logger="mooncake-pd-proxy"):
        response = asyncio.run(proxy._stream_decode("POST", "/v1/completions", {"stream": True}))

    assert isinstance(response, proxy.JSONResponse)
    assert response.status_code == status
    assert json.loads(response.body)["error"]["type"] == error_type
    assert f"decode backend {logged}" in caplog.text
    assert type(error).__name__ in caplog.text
    client.aclose.assert_awaited_once_with()


def test_a_connect_timeout_reaches_the_client_as_503_not_500(monkeypatch) -> None:
    """End to end through the app, as the audit reproduced it."""

    class _TimingOutClient:
        def build_request(self, *_args: object, **_kwargs: object) -> object:
            return object()

        async def send(self, *_args: object, **_kwargs: object) -> None:
            raise proxy.httpx.ConnectTimeout("timed out")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        proxy, "DECODE_URL", "https://ep-decode.gco-inference.svc.cluster.local:8443"
    )
    monkeypatch.setattr(proxy, "_new_client", _TimingOutClient)
    with TestClient(proxy.app, raise_server_exceptions=False) as test_client:
        response = test_client.post("/v1/models/x", json={"a": 1})
    assert response.status_code == 503
    assert response.json()["error"]["type"] == "no_decode_backend"


def test_stream_decode_streams_decode_response(monkeypatch) -> None:
    """The decode body is relayed chunk-for-chunk and the upstream is closed."""
    upstream = _FakeStreamResponse(
        [b"hello ", b"world"], content_type="application/x-ndjson", status_code=200
    )
    client = MagicMock()
    client.build_request = MagicMock(return_value="REQ")
    client.send = AsyncMock(return_value=upstream)
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    _install_client(monkeypatch, client)

    response, chunks = asyncio.run(
        _drive(proxy._stream_decode("POST", "/v1/chat/completions", {"stream": False}))
    )

    assert isinstance(response, proxy.StreamingResponse)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-ndjson"
    assert chunks == [b"hello ", b"world"]
    assert upstream.closed is True
    client.send.assert_awaited_once()


def test_stream_decode_uses_event_stream_media_type_when_streaming(monkeypatch) -> None:
    """A streaming request is served as text/event-stream regardless of upstream type."""
    upstream = _FakeStreamResponse([b"data: tok\n\n"], content_type="application/json")
    client = MagicMock()
    client.build_request = MagicMock(return_value="REQ")
    client.send = AsyncMock(return_value=upstream)
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    _install_client(monkeypatch, client)

    response, chunks = asyncio.run(
        _drive(proxy._stream_decode("POST", "/v1/completions", {"stream": True}))
    )

    assert response.headers["content-type"] == "text/event-stream"
    assert chunks == [b"data: tok\n\n"]
    assert upstream.closed is True


def test_admin_add_rejects_when_no_key_configured(monkeypatch) -> None:
    """With no ADMIN_API_KEY configured the admin surface refuses every caller."""
    monkeypatch.setattr(proxy, "ADMIN_API_KEY", "")
    request = _fake_request("/instances/add", headers={"x-admin-api-key": "anything"})

    response = asyncio.run(proxy._admin_add(request))

    assert response.status_code == 403


def test_admin_add_rejects_wrong_key(monkeypatch) -> None:
    """A mismatched key is forbidden even when an admin key is configured."""
    monkeypatch.setattr(proxy, "ADMIN_API_KEY", "secret")
    request = _fake_request("/instances/add", headers={"x-admin-api-key": "nope"})

    response = asyncio.run(proxy._admin_add(request))

    assert response.status_code == 403


def test_admin_add_accepts_matching_header_key(monkeypatch) -> None:
    """The matching x-admin-api-key header authorizes the call."""
    monkeypatch.setattr(proxy, "ADMIN_API_KEY", "secret")
    request = _fake_request("/instances/add", headers={"x-admin-api-key": "secret"})

    response = asyncio.run(proxy._admin_add(request))

    assert response.status_code == 200
    assert json.loads(response.body) == {"status": "ok"}


def test_admin_add_accepts_bearer_token(monkeypatch) -> None:
    """A Bearer Authorization header is also honored as the admin key."""
    monkeypatch.setattr(proxy, "ADMIN_API_KEY", "secret")
    request = _fake_request("/instances/add", headers={"authorization": "Bearer secret"})

    response = asyncio.run(proxy._admin_add(request))

    assert response.status_code == 200


def test_dispatch_routes_admin_path_to_admin_handler(monkeypatch) -> None:
    """A request whose path ends in the admin suffix is handed to the admin guard."""
    monkeypatch.setattr(proxy, "ADMIN_API_KEY", "secret")
    request = _fake_request("/inference/ep/instances/add", headers={"x-admin-api-key": "secret"})

    response = asyncio.run(proxy._dispatch("inference/ep/instances/add", request))

    assert response.status_code == 200


def test_header_policy_matches_authenticated_proxy_boundary() -> None:
    """The standalone ConfigMap program mirrors the outer proxy allowlist."""
    from gco.services.api_routes import inference_proxy

    assert proxy._HOP_BY_HOP_HEADERS == inference_proxy._HOP_BY_HOP_HEADERS
    assert (
        inference_proxy._ALLOWED_REQUEST_HEADERS - {"content-encoding"}
        == proxy._ALLOWED_REQUEST_HEADERS
    )


def test_request_target_without_query() -> None:
    """A request without a query string keeps only its path."""
    assert proxy._request_target(_fake_request("/v1/models")) == "/v1/models"


def test_dispatch_rejects_invalid_json_body() -> None:
    """A body that is not valid JSON is rejected with a 400 before any upstream call."""
    request = _fake_request("/v1/completions", body=b"{not valid json")

    response = asyncio.run(proxy._dispatch("v1/completions", request))

    assert isinstance(response, proxy.JSONResponse)
    assert response.status_code == 400
    assert json.loads(response.body) == {"error": "invalid JSON body"}


@pytest.mark.parametrize("body", [b"null", b"[]", b'"text"', b"1", b"true"])
def test_dispatch_rejects_non_object_json(body: bytes) -> None:
    """Valid JSON scalars and arrays are client errors, not internal failures."""
    request = _fake_request("/v1/completions", body=body)

    response = asyncio.run(proxy._dispatch("v1/completions", request))

    assert isinstance(response, proxy.JSONResponse)
    assert response.status_code == 400
    assert json.loads(response.body) == {"error": "JSON body must be an object"}


def test_dispatch_passes_non_serving_post_straight_to_decode(monkeypatch) -> None:
    """A non-generation POST skips prefill and preserves its query string."""
    upstream = _FakeStreamResponse([b'{"data": []}'])
    client = MagicMock()
    client.post = AsyncMock()
    client.build_request = MagicMock(return_value="REQ")
    client.send = AsyncMock(return_value=upstream)
    monkeypatch.setattr(proxy, "PREFILL_URL", "http://ep-prefill:8000")
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    _install_client(monkeypatch, client)
    request = _fake_request("/v1/models", body=b"{}", query="limit=5")

    response, chunks = asyncio.run(_drive(proxy._dispatch("v1/models", request)))

    assert isinstance(response, proxy.StreamingResponse)
    assert chunks == [b'{"data": []}']
    client.post.assert_not_called()
    client.build_request.assert_called_once_with(
        "POST",
        "http://ep-decode:8000/v1/models?limit=5",
        json={},
        headers=[],
    )
    client.send.assert_awaited_once()


@pytest.mark.parametrize(
    ("path", "body", "answer"),
    [
        (
            "v1/systemone",
            {
                "state": "The invoice total is 120 EUR and was paid late.",
                "questions": {"late": {"type": "noul", "instructions": "Was it paid late?"}},
            },
            b'{"object": "structured_decision"}',
        ),
        (
            "v1/decisions",
            {
                "model": "Qwen/Qwen3-0.6B",
                "input": "The invoice total is 120 EUR and was paid late.",
                "questions": [
                    {"type": "predicate", "name": "late", "instructions": "Was it paid late?"}
                ],
            },
            b'{"model": "Qwen/Qwen3-0.6B", "answers": [], "usage": {}}',
        ),
    ],
    ids=["systemone", "decisions"],
)
def test_dispatch_sends_structured_decisions_to_decode_unchanged(
    monkeypatch, path: str, body: dict, answer: bytes
) -> None:
    """``/v1/systemone`` and ``/v1/decisions`` are decode passthroughs, bodies untouched.

    A decision reads the label probabilities of one forward pass; the
    completion-specific prefill priming (``max_tokens=1``, ``stream=False``,
    ``kv_transfer_params``) would add fields the request schemas do not have,
    and both forbid extra fields.
    """
    upstream = _FakeStreamResponse([answer])
    client = MagicMock()
    client.post = AsyncMock()
    client.build_request = MagicMock(return_value="REQ")
    client.send = AsyncMock(return_value=upstream)
    monkeypatch.setattr(proxy, "PREFILL_URL", "http://ep-prefill:8000")
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    _install_client(monkeypatch, client)
    request = _fake_request(f"/inference/ep/{path}", body=json.dumps(body).encode())

    response, chunks = asyncio.run(_drive(proxy._dispatch(f"inference/ep/{path}", request)))

    assert not proxy._is_serving_path(f"/inference/ep/{path}")
    assert isinstance(response, proxy.StreamingResponse)
    assert chunks == [answer]
    client.post.assert_not_called()
    client.build_request.assert_called_once_with(
        "POST",
        f"http://ep-decode:8000/inference/ep/{path}",
        json=body,
        headers=[],
    )


def test_dispatch_primes_prefill_then_streams_decode_for_serving_path(monkeypatch) -> None:
    """A serving path primes prefill first, then streams the decode response back."""
    prefill_resp = MagicMock()
    prefill_resp.raise_for_status.return_value = None
    prefill_resp.json.return_value = {"kv_transfer_params": {"remote_block_ids": [9]}}
    upstream = _FakeStreamResponse([b"data: hi\n\n"])
    client = MagicMock()
    client.post = AsyncMock(return_value=prefill_resp)
    client.build_request = MagicMock(return_value="REQ")
    client.send = AsyncMock(return_value=upstream)
    monkeypatch.setattr(proxy, "PREFILL_URL", "http://ep-prefill:8000")
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    _install_client(monkeypatch, client)
    request = _fake_request(
        "/v1/completions",
        body=json.dumps({"prompt": "hi", "stream": True}).encode(),
        query="trace=request-1",
    )

    response, chunks = asyncio.run(_drive(proxy._dispatch("v1/completions", request)))

    assert isinstance(response, proxy.StreamingResponse)
    assert chunks == [b"data: hi\n\n"]
    client.post.assert_awaited_once()
    client.build_request.assert_called_once()
    assert client.build_request.call_args.args == (
        "POST",
        "http://ep-decode:8000/v1/completions?trace=request-1",
    )
    client.send.assert_awaited_once()


def test_health_endpoints_remain_local(monkeypatch) -> None:
    """Explicit liveness routes win over the GET passthrough."""
    outbound = MagicMock()
    outbound.send = AsyncMock()
    _install_client(monkeypatch, outbound)

    with TestClient(proxy.app) as client:
        for path in ("/health", "/healthz"):
            response = client.get(path)
            assert response.status_code == 200
            assert response.json() == {"status": "ok"}

    outbound.send.assert_not_called()


def test_get_passthrough_preserves_safe_transport_metadata(monkeypatch) -> None:
    """Model discovery keeps safe headers and strips hop-by-hop framing."""
    upstream = _FakeStreamResponse(
        [b"compressed-model-list"],
        headers={
            "cache-control": "max-age=30",
            "content-encoding": "gzip",
            "content-length": "21",
            "connection": "keep-alive",
            "etag": '"models-v1"',
            "x-request-id": "decode-request",
        },
    )
    client = MagicMock()
    client.build_request = MagicMock(return_value="REQ")
    client.send = AsyncMock(return_value=upstream)
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    _install_client(monkeypatch, client)
    request = _fake_request(
        "/v1/models",
        query="limit=5",
        headers={
            "accept": "application/json",
            "accept-encoding": "gzip",
            "authorization": "Bearer must-not-forward",
            "host": "public.example",
            "if-none-match": '"models-v1"',
            "x-request-id": "outer-request",
        },
    )

    response, chunks = asyncio.run(_drive(proxy._get_passthrough("v1/models", request)))

    assert response.status_code == 200
    assert chunks == [b"compressed-model-list"]
    client.build_request.assert_called_once_with(
        "GET",
        "http://ep-decode:8000/v1/models?limit=5",
        headers=[
            (b"accept", b"application/json"),
            (b"accept-encoding", b"gzip"),
            (b"if-none-match", b'"models-v1"'),
            (b"x-request-id", b"outer-request"),
        ],
    )
    client.send.assert_awaited_once_with("REQ", stream=True)
    assert response.headers["cache-control"] == "max-age=30"
    assert response.headers["content-encoding"] == "gzip"
    assert response.headers["etag"] == '"models-v1"'
    assert response.headers["x-request-id"] == "decode-request"
    assert "content-length" not in response.headers
    assert "connection" not in response.headers


# ---------------------------------------------------------------------------
# One client per upstream call, released however the call ends
# ---------------------------------------------------------------------------


def _asgi_scope(spec_version: str) -> dict:
    """A minimal ASGI HTTP scope for driving a response directly."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": "POST",
        "path": "/v1/completions",
        "headers": [],
    }


def _decode_client(upstream: _FakeStreamResponse) -> MagicMock:
    client = MagicMock()
    client.build_request = MagicMock(return_value="REQ")
    client.send = AsyncMock(return_value=upstream)
    return client


@pytest.mark.parametrize("failure", [None, RuntimeError("prefill exploded")])
def test_prime_prefill_closes_its_client_whatever_happens(monkeypatch, failure) -> None:
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"kv_transfer_params": {"remote_block_ids": [3]}}
    client = MagicMock()
    client.post = AsyncMock(return_value=resp, side_effect=failure)
    monkeypatch.setattr(proxy, "PREFILL_URL", "http://ep-prefill:8000")
    factory = _install_client(monkeypatch, client)

    result = asyncio.run(proxy._prime_prefill("/v1/completions", {"prompt": "hi"}))

    assert result == ({} if failure else {"remote_block_ids": [3]})
    factory.assert_called_once_with()
    client.aclose.assert_awaited_once_with()


def test_prime_prefill_without_usable_trust_lets_decode_serve(monkeypatch, caplog) -> None:
    """Priming stays best-effort when the CA cannot be loaded for its call."""
    monkeypatch.setattr(proxy, "PREFILL_URL", "https://ep-prefill:8443")
    monkeypatch.setattr(proxy, "_new_client", MagicMock(side_effect=FileNotFoundError("ca.crt")))

    with caplog.at_level(logging.WARNING, logger="mooncake-pd-proxy"):
        result = asyncio.run(proxy._prime_prefill("/v1/completions", {"prompt": "hi"}))

    assert result == {}
    assert "prefill priming failed" in caplog.text


def test_stream_decode_without_usable_trust_is_no_backend(monkeypatch, caplog) -> None:
    """A CA that stopped loading fails closed, like a decode it cannot verify."""
    monkeypatch.setattr(proxy, "DECODE_URL", "https://ep-decode:8443")
    monkeypatch.setattr(proxy, "_new_client", MagicMock(side_effect=ssl.SSLError("not a CA")))

    with caplog.at_level(logging.WARNING, logger="mooncake-pd-proxy"):
        response = asyncio.run(proxy._stream_decode("POST", "/v1/completions", {"stream": False}))

    assert isinstance(response, proxy.JSONResponse)
    assert response.status_code == proxy.NO_DECODE_STATUS
    assert json.loads(response.body)["error"]["type"] == "no_decode_backend"
    assert "decode backend trust is unavailable" in caplog.text


def test_stream_decode_releases_the_client_when_the_request_cannot_be_built(monkeypatch) -> None:
    client = MagicMock()
    client.build_request = MagicMock(side_effect=ValueError("unencodable request"))
    client.send = AsyncMock()
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    _install_client(monkeypatch, client)

    with pytest.raises(ValueError, match="unencodable request"):
        asyncio.run(proxy._stream_decode("GET", "/v1/models"))

    client.send.assert_not_called()
    client.aclose.assert_awaited_once_with()


def test_stream_decode_relays_the_body_and_releases_its_client(monkeypatch) -> None:
    upstream = _FakeStreamResponse([b"one ", b"two"])
    client = _decode_client(upstream)
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    _install_client(monkeypatch, client)

    _response, chunks = asyncio.run(_drive(proxy._stream_decode("GET", "/v1/models")))

    assert chunks == [b"one ", b"two"]
    assert upstream.closed is True
    client.aclose.assert_awaited_once_with()
    assert proxy._closing == set()


def test_a_failed_response_close_still_closes_the_client() -> None:
    upstream = _FakeStreamResponse([], close_error=RuntimeError("close failed"))
    client = MagicMock()
    client.aclose = AsyncMock()

    with pytest.raises(RuntimeError, match="close failed"):
        asyncio.run(proxy._release_upstream(upstream, client))

    client.aclose.assert_awaited_once_with()


def test_decode_stream_releases_its_client_when_the_caller_left_first() -> None:
    """The body generator never starts; the response still releases the upstream."""
    upstream = _FakeStreamResponse([b"never relayed"])
    client = MagicMock()
    client.aclose = AsyncMock()
    streamed = proxy._DecodeStreamingResponse(upstream, client, want_stream=False)

    async def receive() -> dict:
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        # The caller hung up while decode was answering (ASGI 2.4 servers
        # report that as OSError), so the headers never leave.
        raise OSError("caller disconnected")

    with pytest.raises(ClientDisconnect):
        asyncio.run(streamed(_asgi_scope("2.4"), receive, send))

    assert upstream.iterated is False
    assert upstream.closed is True
    client.aclose.assert_awaited()


def test_decode_stream_releases_its_client_when_cancelled_before_the_body() -> None:
    """A disconnect seen before the first chunk cancels the relay before it starts."""
    upstream = _FakeStreamResponse([b"never relayed"])
    client = MagicMock()
    client.aclose = AsyncMock()
    streamed = proxy._DecodeStreamingResponse(upstream, client, want_stream=True)
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)
        # A middleware's send yields to the loop, where the disconnect lands.
        await asyncio.sleep(0)

    asyncio.run(streamed(_asgi_scope("2.3"), receive, send))

    assert [message["type"] for message in sent] == ["http.response.start"]
    assert upstream.iterated is False
    assert upstream.closed is True
    client.aclose.assert_awaited()


# ---------------------------------------------------------------------------
# Header values cross the proxy byte for byte
# ---------------------------------------------------------------------------

_UTF8_BEYOND_LATIN1 = "gpt—日本".encode()
_LATIN1_BYTE = b"caf\xe9"


def test_request_headers_forward_non_ascii_values_byte_for_byte() -> None:
    """httpx encodes str values as ASCII; the raw bytes reach decode as sent."""
    request = SimpleNamespace(
        headers=Headers(
            raw=[
                (b"user-agent", _UTF8_BEYOND_LATIN1),
                (b"x-request-id", _LATIN1_BYTE),
                (b"authorization", _UTF8_BEYOND_LATIN1),
            ]
        )
    )

    assert proxy._request_headers(request) == [
        (b"user-agent", _UTF8_BEYOND_LATIN1),
        (b"x-request-id", _LATIN1_BYTE),
    ]


def test_decode_headers_are_relayed_byte_for_byte(monkeypatch) -> None:
    """Starlette would re-encode str values as latin-1: a 500 or a transcoded value."""
    upstream = _FakeStreamResponse(
        [b"{}"],
        content_type=None,
        headers=[
            (b"X-Model-Name", _UTF8_BEYOND_LATIN1),
            (b"x-legacy", _LATIN1_BYTE),
            (b"Link", b"</a>; rel=a"),
            (b"Link", b"</b>; rel=b"),
            (b"Content-Length", b"2"),
        ],
    )
    client = _decode_client(upstream)
    monkeypatch.setattr(proxy, "DECODE_URL", "http://ep-decode:8000")
    _install_client(monkeypatch, client)

    response, chunks = asyncio.run(_drive(proxy._stream_decode("GET", "/v1/models")))

    assert chunks == [b"{}"]
    # Without an upstream content type the proxy still labels the JSON body.
    assert response.raw_headers == [
        (b"x-model-name", _UTF8_BEYOND_LATIN1),
        (b"x-legacy", _LATIN1_BYTE),
        (b"link", b"</a>; rel=a"),
        (b"link", b"</b>; rel=b"),
        (b"content-type", b"application/json"),
    ]
