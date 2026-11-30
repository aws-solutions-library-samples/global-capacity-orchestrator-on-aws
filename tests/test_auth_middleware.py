"""
Tests for gco/services/auth_middleware.py. FastAPI backend HMAC middleware —
unauthenticated-path allowlist (`/healthz`, `/readyz`, `/metrics`,
`/api/v1/health`), exact method/target/body binding, timestamp freshness, nonce
replay rejection, explicit `GCO_DEV_MODE` bypass, AWSCURRENT/AWSPENDING
rotation, bounded stale-key fallback, and the key refresh off the event loop
(one refresh at a time, retried from the end of a failed one). Autouse
fixtures reset both key and replay caches.

Exercises the FastAPI authentication middleware that validates unique,
short-lived HMAC request envelopes using signing keys cached from Secrets
Manager. Coverage includes the unauthenticated-path allowlist (/healthz,
/readyz, /metrics, /api/v1/health), the explicit GCO_DEV_MODE bypass,
AWSCURRENT/AWSPENDING key rotation, replay rejection, bounded stale-cache
fallback, and refresh throttling. An autouse fixture resets all module-level
cache, timing, client, and nonce state between tests.

``TestKeyRefreshOffTheEventLoop`` holds a stand-in Secrets Manager's read open
in the refresh thread and drives requests through the app on the test's own
event loop: a probe is answered while the read waits, concurrent requests
share one refresh, each cache state gets the answer it got when the refresh
ran on the loop, and an outage costs one attempt per retry interval. Every
wait is on an event, never on elapsed time.
"""

import asyncio
import contextvars
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, MagicMock, patch

import pytest
from botocore.exceptions import ConnectTimeoutError
from fastapi import FastAPI
from fastapi.testclient import TestClient

import gco.services.auth_middleware as auth_module
from gco.services.auth_middleware import (
    UNAUTHENTICATED_PATHS,
    AuthenticationMiddleware,
    clear_token_cache,
    get_secret_token,
    get_secrets_client,
    get_valid_tokens,
    get_valid_tokens_async,
)

#: ``AUTH_SECRET_ARN`` for the tests below: the middleware only needs one set,
#: and the stand-in Secrets Manager ignores the id.
_SECRET_ID = "test-auth-secret"
#: Bounds a wait that only a broken run reaches; no test asserts a duration.
_HANG_GUARD_SECONDS = 30.0


def _signed_headers(
    signing_key: str,
    method: str,
    target: str,
    body: str = "",
    *,
    nonce: str | None = None,
) -> dict[str, str]:
    """Build the same one-request HMAC envelope as the trusted proxy Lambda."""
    timestamp = str(int(time.time()))
    request_nonce = nonce or secrets.token_hex(16)
    content_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    canonical = "\n".join(["v1", timestamp, request_nonce, method.upper(), target, content_hash])
    signature = hmac.new(
        signing_key.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "x-gco-signature-version": "v1",
        "x-gco-signature": signature,
        "x-gco-timestamp": timestamp,
        "x-gco-nonce": request_nonce,
        "x-gco-content-sha256": content_hash,
    }


async def _asgi_status(
    app: FastAPI, method: str, path: str, headers: list[tuple[bytes, bytes]]
) -> int:
    """Drive ``app`` with exactly the header bytes a server would pass it.

    TestClient round-trips header values through ``str`` and re-encodes them
    as UTF-8, so it cannot deliver the byte sequences a real server does. An
    unhandled error propagates here rather than becoming a 500.
    """
    status, _body = await _asgi_exchange(app, method, path, headers)
    return status


async def _asgi_request(
    app: FastAPI, method: str, path: str, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    """Send one bodiless request through ``app`` on the running event loop.

    Returns the status and the decoded JSON body. TestClient runs the app on
    an event loop of its own in another thread; the requests here share the
    test's loop, as the requests a server handles share its loop.
    """
    raw = [(name.encode(), value.encode()) for name, value in (headers or {}).items()]
    status, body = await _asgi_exchange(app, method, path, raw)
    return status, json.loads(body)


async def _asgi_exchange(
    app: FastAPI, method: str, path: str, headers: list[tuple[bytes, bytes]]
) -> tuple[int, bytes]:
    """Run one bodiless request through ``app``; return the status and body bytes."""
    messages: list[dict[str, Any]] = []
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("test-client", 1234),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)
    status = next(int(m["status"]) for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return status, body


@pytest.fixture(autouse=True)
def reset_cache():
    """Reset signing-key cache, monotonic timers, client, and replay nonces."""
    clear_token_cache()
    auth_module._secrets_client = None
    yield
    clear_token_cache()
    auth_module._secrets_client = None


@pytest.fixture
def app_with_middleware():
    """Create FastAPI app with authentication middleware."""
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware)

    @app.get("/api/v1/health")
    async def get_health():  # nosemgrep: useless-inner-function
        return {"status": "healthy"}

    @app.get("/healthz")
    async def healthz():  # nosemgrep: useless-inner-function
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():  # nosemgrep: useless-inner-function
        return {"status": "ready"}

    @app.get("/metrics")
    async def metrics():  # nosemgrep: useless-inner-function
        return {"metrics": []}

    @app.post("/api/v1/manifests")
    async def submit_manifest():  # nosemgrep: useless-inner-function
        return {"success": True}

    return app


class TestUnauthenticatedPaths:
    """Tests for unauthenticated path handling."""

    def test_healthz_bypasses_auth(self, app_with_middleware):
        """Test /healthz endpoint bypasses authentication."""
        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:test"},
            ),
            patch(
                "gco.services.auth_middleware.get_valid_tokens_async", return_value={"secret-token"}
            ),
        ):
            client = TestClient(app_with_middleware)
            response = client.get("/healthz")
            assert response.status_code == 200

    def test_readyz_bypasses_auth(self, app_with_middleware):
        """Test /readyz endpoint bypasses authentication."""
        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:test"},
            ),
            patch(
                "gco.services.auth_middleware.get_valid_tokens_async", return_value={"secret-token"}
            ),
        ):
            client = TestClient(app_with_middleware)
            response = client.get("/readyz")
            assert response.status_code == 200

    def test_metrics_bypasses_auth(self, app_with_middleware):
        """Test /metrics endpoint bypasses authentication."""
        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:test"},
            ),
            patch(
                "gco.services.auth_middleware.get_valid_tokens_async", return_value={"secret-token"}
            ),
        ):
            client = TestClient(app_with_middleware)
            response = client.get("/metrics")
            assert response.status_code == 200

    def test_unauthenticated_paths_constant(self):
        """Test UNAUTHENTICATED_PATHS contains expected paths."""
        assert "/healthz" in UNAUTHENTICATED_PATHS
        assert "/readyz" in UNAUTHENTICATED_PATHS
        assert "/metrics" in UNAUTHENTICATED_PATHS
        assert "/api/v1/health" in UNAUTHENTICATED_PATHS

    def test_unauthenticated_paths_is_the_shared_fastapi_free_set(self):
        """The middleware re-exports the set ConfigLoader checks GA's health path against."""
        import subprocess
        import sys

        from gco import unauthenticated_paths

        assert UNAUTHENTICATED_PATHS is unauthenticated_paths.UNAUTHENTICATED_PATHS
        probe = (
            "import sys, gco.unauthenticated_paths, gco.config.config_loader; "
            "sys.exit(int(bool({'fastapi', 'starlette'} & set(sys.modules))))"
        )
        assert subprocess.run([sys.executable, "-c", probe], check=False).returncode == 0

    def test_api_health_bypasses_auth(self, app_with_middleware):
        """Test /api/v1/health bypasses authentication for GA health checks."""
        with (
            patch.dict(
                os.environ,
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123:secret:test"},
            ),
        ):
            client = TestClient(app_with_middleware)
            response = client.get("/api/v1/health")
            assert response.status_code == 200


class TestAuthenticatedPaths:
    """Tests for signed backend request handling."""

    def test_valid_signature_allows_request(self, app_with_middleware):
        """A valid per-request envelope allows the request through."""
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid-key"}
        ):
            client = TestClient(app_with_middleware, raise_server_exceptions=False)
            response = client.post(
                "/api/v1/manifests",
                headers=_signed_headers("valid-key", "POST", "/api/v1/manifests"),
            )
            assert response.status_code == 200

    def test_signature_from_unknown_key_returns_403(self, app_with_middleware):
        """An otherwise well-formed envelope signed by another key is rejected."""
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid-key"}
        ):
            client = TestClient(app_with_middleware, raise_server_exceptions=False)
            response = client.post(
                "/api/v1/manifests",
                headers=_signed_headers("wrong-key", "POST", "/api/v1/manifests"),
            )
            assert response.status_code == 403

    def test_missing_signature_returns_403(self, app_with_middleware):
        """A request without an HMAC envelope is rejected."""
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid-key"}
        ):
            client = TestClient(app_with_middleware, raise_server_exceptions=False)
            response = client.post("/api/v1/manifests")
            assert response.status_code == 403

    def test_incomplete_signature_returns_403(self, app_with_middleware):
        """A partial envelope cannot be treated as backend authentication."""
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid-key"}
        ):
            client = TestClient(app_with_middleware, raise_server_exceptions=False)
            response = client.post(
                "/api/v1/manifests",
                headers={"x-gco-signature-version": "v1", "x-gco-signature": ""},
            )
            assert response.status_code == 403

    @pytest.mark.parametrize(
        ("header", "value"),
        [
            # 64 latin-1 bytes, so 64 characters once Starlette decodes them.
            ("x-gco-signature", b"\xe9" * 64),
            ("x-gco-content-sha256", b"\xe9" * 64),
            # 64 bytes of UTF-8, which Starlette decodes into 64 characters.
            ("x-gco-signature", "é".encode() * 32),
            # Right length and alphabet, wrong case: neither signer emits it.
            ("x-gco-signature", b"A" * 64),
        ],
    )
    def test_a_non_hex_digest_header_is_403_not_500(self, app_with_middleware, header, value):
        """hmac.compare_digest raises TypeError for non-ASCII str input, which was a 500."""
        signed = _signed_headers("valid-key", "POST", "/api/v1/manifests")
        raw = [(name.encode(), text.encode()) for name, text in signed.items() if name != header]
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid-key"}
        ):
            status = asyncio.run(
                _asgi_status(
                    app_with_middleware,
                    "POST",
                    "/api/v1/manifests",
                    [*raw, (header.encode(), value)],
                )
            )
        assert status == 403

    def test_the_raw_asgi_path_accepts_a_valid_envelope(self, app_with_middleware):
        """Control for the test above: the same raw path lets a signed request through."""
        signed = _signed_headers("valid-key", "POST", "/api/v1/manifests")
        raw = [(name.encode(), text.encode()) for name, text in signed.items()]
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid-key"}
        ):
            status = asyncio.run(
                _asgi_status(app_with_middleware, "POST", "/api/v1/manifests", raw)
            )
        assert status == 200

    def test_pending_key_allowed_during_rotation(self, app_with_middleware):
        """AWSCURRENT and AWSPENDING keys can sign distinct requests during rotation."""
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async",
            return_value={"current-key", "pending-key"},
        ):
            client = TestClient(app_with_middleware, raise_server_exceptions=False)
            response1 = client.post(
                "/api/v1/manifests",
                headers=_signed_headers("current-key", "POST", "/api/v1/manifests"),
            )
            response2 = client.post(
                "/api/v1/manifests",
                headers=_signed_headers("pending-key", "POST", "/api/v1/manifests"),
            )
            assert response1.status_code == 200
            assert response2.status_code == 200

    def test_replayed_envelope_is_rejected(self, app_with_middleware):
        """The same valid nonce cannot authenticate two backend requests."""
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid-key"}
        ):
            client = TestClient(app_with_middleware, raise_server_exceptions=False)
            headers = _signed_headers("valid-key", "POST", "/api/v1/manifests")

            first = client.post("/api/v1/manifests", headers=headers)
            replay = client.post("/api/v1/manifests", headers=headers)

            assert first.status_code == 200
            assert replay.status_code == 403


class TestReplayNonceCache:
    """``_accept_nonce``: each nonce lives for its envelope's whole window."""

    def test_a_nonce_signed_ahead_of_this_clock_is_kept_until_its_window_closes(self):
        import gco.services.auth_middleware as auth_module

        window = auth_module.SIGNATURE_MAX_AGE_SECONDS
        now = 1_000_000.0
        signed_at = now + window  # the latest timestamp the freshness check accepts
        nonce = "a" * 32
        assert auth_module._accept_nonce(nonce, now, signed_at) is True
        # Past now + window, the envelope is still fresh (within the window of
        # its timestamp), so a replay must still find its nonce.
        replayed_at = now + window + 1
        assert abs(replayed_at - signed_at) <= window
        assert auth_module._accept_nonce(nonce, replayed_at, signed_at) is False
        # Once the timestamp's window has closed, the entry goes.
        assert auth_module._accept_nonce("b" * 32, signed_at + window + 1, signed_at + window + 1)
        assert nonce not in auth_module._seen_nonces

    def test_a_nonce_signed_behind_this_clock_is_kept_for_the_window_from_now(self):
        import gco.services.auth_middleware as auth_module

        window = auth_module.SIGNATURE_MAX_AGE_SECONDS
        now = 1_000_000.0
        assert auth_module._accept_nonce("a" * 32, now, now - window) is True
        assert auth_module._seen_nonces == {"a" * 32: now + window}

    def test_every_expired_entry_is_dropped_whatever_its_place(self):
        import gco.services.auth_middleware as auth_module

        # "behind" expired, though added after a live entry.
        auth_module._seen_nonces.update({"first": 5.0, "live": 50.0, "behind": 6.0})
        assert auth_module._accept_nonce("new", 10.0, 10.0) is True
        assert set(auth_module._seen_nonces) == {"live", "new"}
        assert sorted(auth_module._nonce_expiries) == sorted(
            [(50.0, "live"), (10.0 + auth_module.SIGNATURE_MAX_AGE_SECONDS, "new")]
        )

    def test_a_full_cache_evicts_the_entry_that_expires_first(self, monkeypatch):
        import gco.services.auth_middleware as auth_module

        monkeypatch.setattr(auth_module, "_MAX_TRACKED_NONCES", 2)
        auth_module._seen_nonces.update({"older": 100.0, "newer": 90.0})
        assert auth_module._accept_nonce("new", 10.0, 10.0) is True
        assert set(auth_module._seen_nonces) == {"older", "new"}

    def test_a_clock_that_steps_back_does_not_cost_a_live_nonce(self, monkeypatch):
        import gco.services.auth_middleware as auth_module

        window = auth_module.SIGNATURE_MAX_AGE_SECONDS
        monkeypatch.setattr(auth_module, "_MAX_TRACKED_NONCES", 3)
        kept = "a" * 32
        assert auth_module._accept_nonce(kept, 1_000.0, 1_000.0) is True
        # The clock steps back 20 s: these entries expire before the first one,
        # though they were added after it, and they fill the cache.
        assert auth_module._accept_nonce("b" * 32, 980.0, 980.0) is True
        assert auth_module._accept_nonce("c" * 32, 980.0, 980.0) is True
        # Once those expire, the next request drops them and keeps the first.
        later = 980.0 + window + 2
        assert later < 1_000.0 + window
        assert auth_module._accept_nonce("d" * 32, later, later) is True
        assert auth_module._accept_nonce(kept, later, 1_000.0) is False
        assert set(auth_module._seen_nonces) == {kept, "d" * 32}

    def test_clearing_the_caches_clears_the_expiry_index(self):
        import gco.services.auth_middleware as auth_module

        assert auth_module._accept_nonce("a" * 32, 10.0, 10.0) is True
        clear_token_cache()
        assert auth_module._seen_nonces == {}
        assert auth_module._nonce_expiries == []

    def test_the_signature_check_passes_the_envelope_timestamp(self, app_with_middleware):
        import gco.services.auth_middleware as auth_module

        headers = _signed_headers("valid-key", "POST", "/api/v1/manifests")
        with (
            patch(
                "gco.services.auth_middleware.get_valid_tokens_async",
                return_value={"valid-key"},
            ),
            patch.object(auth_module, "_accept_nonce", return_value=True) as accept,
        ):
            client = TestClient(app_with_middleware, raise_server_exceptions=False)
            assert client.post("/api/v1/manifests", headers=headers).status_code == 200
        nonce, now, signed_at = accept.call_args.args
        assert nonce == headers["x-gco-nonce"]
        assert signed_at == int(headers["x-gco-timestamp"])
        assert abs(now - signed_at) <= auth_module.SIGNATURE_MAX_AGE_SECONDS


class TestDevelopmentMode:
    """Tests for development mode (explicit GCO_DEV_MODE flag required)."""

    def test_dev_mode_allows_requests_when_no_secret(self, app_with_middleware):
        """Test requests allowed when GCO_DEV_MODE=true and AUTH_SECRET_ARN not set."""
        with (
            patch.dict("os.environ", {"GCO_DEV_MODE": "true"}, clear=True),
            patch("gco.services.auth_middleware.get_valid_tokens_async", return_value=set()),
        ):
            client = TestClient(app_with_middleware)
            response = client.post("/api/v1/manifests")
            assert response.status_code == 200

    def test_no_secret_no_dev_mode_returns_503(self, app_with_middleware):
        """Test requests denied when AUTH_SECRET_ARN not set and GCO_DEV_MODE not enabled."""
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("gco.services.auth_middleware.get_valid_tokens_async", return_value=set()),
        ):
            client = TestClient(app_with_middleware, raise_server_exceptions=False)
            response = client.post("/api/v1/manifests")
            assert response.status_code == 503

    def test_warning_logged_when_dev_mode(self, app_with_middleware):
        """Test warning is logged when dev mode bypasses auth."""
        with (
            patch.dict("os.environ", {"GCO_DEV_MODE": "true"}, clear=True),
            patch("gco.services.auth_middleware.get_valid_tokens_async", return_value=set()),
            patch("gco.services.auth_middleware.logger") as mock_logger,
        ):
            client = TestClient(app_with_middleware)
            client.post("/api/v1/manifests")
            # Warning should be logged about bypassed auth
            mock_logger.warning.assert_called()


class TestGetSecretToken:
    """Tests for get_secret_token and get_valid_tokens functions."""

    def test_returns_none_when_no_arn(self):
        """Test returns None when AUTH_SECRET_ARN not set."""
        with patch.dict("os.environ", {}, clear=True):
            result = get_secret_token()
            assert result is None

    def test_get_valid_tokens_returns_empty_set_when_no_arn(self):
        """Test get_valid_tokens returns empty set when AUTH_SECRET_ARN not set."""
        with patch.dict("os.environ", {}, clear=True):
            result = get_valid_tokens()
            assert result == set()

    def test_a_refresh_without_a_secret_reads_nothing_and_records_no_attempt(self):
        """Called directly, _refresh_cache needs AUTH_SECRET_ARN like the accessors do."""
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("gco.services.auth_middleware.get_secrets_client") as client,
        ):
            assert auth_module._refresh_cache() is False

        client.assert_not_called()
        assert auth_module._last_refresh_attempt == 0.0

    def test_fetches_secret_from_secrets_manager(self):
        """Test fetches secret from Secrets Manager."""
        mock_secrets = MagicMock()
        mock_secrets.get_secret_value.return_value = {
            "SecretString": '{"token": "my-secret-token"}'
        }
        # Mock ResourceNotFoundException for AWSPENDING
        mock_secrets.exceptions.ResourceNotFoundException = Exception

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:test"},
            ),
            patch("gco.services.auth_middleware.get_secrets_client", return_value=mock_secrets),
        ):
            result = get_valid_tokens()
            assert "my-secret-token" in result

    def test_fetches_both_current_and_pending(self):
        """Test fetches both AWSCURRENT and AWSPENDING tokens during rotation."""
        mock_secrets = MagicMock()

        def mock_get_secret(SecretId, VersionStage):
            if VersionStage == "AWSCURRENT":
                return {"SecretString": '{"token": "current-token"}'}
            elif VersionStage == "AWSPENDING":
                return {"SecretString": '{"token": "pending-token"}'}

        mock_secrets.get_secret_value.side_effect = mock_get_secret
        mock_secrets.exceptions.ResourceNotFoundException = Exception

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:test"},
            ),
            patch("gco.services.auth_middleware.get_secrets_client", return_value=mock_secrets),
        ):
            result = get_valid_tokens()
            assert "current-token" in result
            assert "pending-token" in result
            assert len(result) == 2

    def test_caches_tokens_with_ttl(self):
        """Test tokens are cached and reused within TTL."""
        mock_secrets = MagicMock()
        mock_secrets.get_secret_value.return_value = {"SecretString": '{"token": "cached-token"}'}
        mock_secrets.exceptions.ResourceNotFoundException = Exception

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:test"},
            ),
            patch("gco.services.auth_middleware.get_secrets_client", return_value=mock_secrets),
        ):
            result1 = get_valid_tokens()
            first_refresh_calls = mock_secrets.get_secret_value.call_count
            # Second call should use cache without querying any secret stage.
            result2 = get_valid_tokens()

            assert result1 == result2
            assert first_refresh_calls == 3
            assert mock_secrets.get_secret_value.call_count == first_refresh_calls
            assert [
                call.kwargs["VersionStage"] for call in mock_secrets.get_secret_value.call_args_list
            ] == ["AWSCURRENT", "AWSPENDING", "AWSPREVIOUS"]

    def test_clear_token_cache(self):
        """Test clear_token_cache resets the cache."""
        import gco.services.auth_middleware as auth_module

        auth_module._cached_tokens = {"old-key"}
        auth_module._token_expirations = {"old-key": time.time() + 60}
        auth_module._cache_timestamp = 999999.0
        auth_module._last_successful_refresh = 999999.0
        auth_module._last_refresh_attempt = 999999.0
        auth_module._seen_nonces["0" * 32] = time.time() + 30

        clear_token_cache()

        assert auth_module._cached_tokens == set()
        assert auth_module._token_expirations == {}
        assert auth_module._cache_timestamp == 0.0
        assert auth_module._last_successful_refresh == 0.0
        assert auth_module._last_refresh_attempt == 0.0
        assert auth_module._seen_nonces == {}


class TestGetSecretsClient:
    """Tests for get_secrets_client function."""

    def test_creates_boto3_client(self):
        """Test creates boto3 Secrets Manager client with region from ARN."""
        # Reset the cached client
        import gco.services.auth_middleware as auth_module

        auth_module._secrets_client = None

        with (
            patch("gco.services.auth_middleware.boto3") as mock_boto3,
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-2:123456:secret:test"},
            ),
        ):
            mock_client = MagicMock()
            mock_boto3.client.return_value = mock_client

            result = get_secrets_client()

            mock_boto3.client.assert_called_once_with(
                "secretsmanager", region_name="us-east-2", config=ANY
            )
            assert result == mock_client

    def test_creates_client_with_no_region_when_arn_missing(self):
        """Test creates boto3 client with None region when ARN not set."""
        import gco.services.auth_middleware as auth_module

        auth_module._secrets_client = None

        with (
            patch("gco.services.auth_middleware.boto3") as mock_boto3,
            patch.dict("os.environ", {}, clear=True),
        ):
            mock_client = MagicMock()
            mock_boto3.client.return_value = mock_client

            result = get_secrets_client()

            mock_boto3.client.assert_called_once_with(
                "secretsmanager", region_name=None, config=ANY
            )
            assert result == mock_client

    def test_reuses_existing_client(self):
        """Test reuses existing client on subsequent calls."""
        import gco.services.auth_middleware as auth_module

        auth_module._secrets_client = None

        with patch("gco.services.auth_middleware.boto3") as mock_boto3:
            mock_client = MagicMock()
            mock_boto3.client.return_value = mock_client

            # First call
            result1 = get_secrets_client()
            # Second call
            result2 = get_secrets_client()

            # Should only create client once
            assert mock_boto3.client.call_count == 1
            assert result1 == result2

    def test_the_client_has_bounded_timeouts_and_retries(self):
        """The keys are read inside a request, on the event loop, so the read is bounded.

        3-second connect and 10-second read timeouts and three attempts in
        standard mode, not botocore's 60-second timeouts and five legacy
        attempts, and each client built gets a ``Config`` of its own.
        """
        import gco.services.auth_middleware as auth_module

        with (
            patch("gco.services.auth_middleware.boto3") as mock_boto3,
            patch.dict("os.environ", {}, clear=True),
        ):
            auth_module._secrets_client = None
            get_secrets_client()
            auth_module._secrets_client = None
            get_secrets_client()

        first, second = (call.kwargs["config"] for call in mock_boto3.client.call_args_list)
        assert (first.connect_timeout, first.read_timeout, first.retries) == (
            3,
            10,
            {"max_attempts": 2, "mode": "standard"},
        )
        assert second is not first
        assert second.retries is not first.retries


class TestMiddlewareLogging:
    """Tests for middleware logging behavior."""

    def test_logs_invalid_token_attempt(self, app_with_middleware):
        """Test logs warning on invalid token attempt."""
        with (
            patch(
                "gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid-token"}
            ),
            patch("gco.services.auth_middleware.logger") as mock_logger,
        ):
            client = TestClient(app_with_middleware, raise_server_exceptions=False)
            client.post(
                "/api/v1/manifests",
                headers=_signed_headers("invalid-key", "POST", "/api/v1/manifests"),
            )
            mock_logger.warning.assert_called()


class TestHeaderCaseSensitivity:
    """Tests for signature header case handling."""

    def test_lowercase_headers_work(self, app_with_middleware):
        """The lowercase names generated by the proxy are accepted."""
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid-key"}
        ):
            client = TestClient(app_with_middleware)
            response = client.post(
                "/api/v1/manifests",
                headers=_signed_headers("valid-key", "POST", "/api/v1/manifests"),
            )
            assert response.status_code == 200

    def test_mixed_case_headers_work(self, app_with_middleware):
        """HTTP case-insensitivity applies to every signature field."""
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid-key"}
        ):
            headers = {
                "-".join(part.capitalize() for part in name.split("-")): value
                for name, value in _signed_headers("valid-key", "POST", "/api/v1/manifests").items()
            }
            client = TestClient(app_with_middleware)
            response = client.post("/api/v1/manifests", headers=headers)
            assert response.status_code == 200


class TestSecretRotation:
    """Tests for signing-key rotation support."""

    @pytest.mark.parametrize("signing_key", ["current-key", "pending-key"])
    def test_accepts_current_and_pending_keys(self, app_with_middleware, signing_key):
        """Both AWSCURRENT and AWSPENDING keys authenticate fresh envelopes."""
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async",
            return_value={"current-key", "pending-key"},
        ):
            client = TestClient(app_with_middleware)
            response = client.post(
                "/api/v1/manifests",
                headers=_signed_headers(signing_key, "POST", "/api/v1/manifests"),
            )
            assert response.status_code == 200

    def test_rejects_old_key_after_rotation(self, app_with_middleware):
        """An old key no longer authenticates once it leaves the cache."""
        with patch(
            "gco.services.auth_middleware.get_valid_tokens_async",
            return_value={"new-current-key"},
        ):
            client = TestClient(app_with_middleware, raise_server_exceptions=False)
            response = client.post(
                "/api/v1/manifests",
                headers=_signed_headers("old-key", "POST", "/api/v1/manifests"),
            )
            assert response.status_code == 403


# =============================================================================
# Additional coverage tests for gco/services/auth_middleware.py
# =============================================================================


class TestAuthMiddlewareErrorHandlingExtended:
    """Extended tests for auth middleware error handling paths."""

    def test_refresh_cache_awscurrent_exception(self):
        """Test _refresh_cache handles AWSCURRENT fetch exception."""
        from gco.services.auth_middleware import _refresh_cache, get_valid_tokens

        mock_secrets = MagicMock()
        mock_secrets.get_secret_value.side_effect = Exception("Connection error")
        mock_secrets.exceptions.ResourceNotFoundException = Exception

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123:secret:test"},
            ),
            patch("gco.services.auth_middleware.get_secrets_client", return_value=mock_secrets),
        ):
            _refresh_cache()
            tokens = get_valid_tokens()
            assert tokens == set()

    def test_refresh_cache_awspending_generic_exception(self):
        """Test _refresh_cache handles AWSPENDING generic exception."""
        from gco.services.auth_middleware import _refresh_cache

        mock_secrets = MagicMock()

        def mock_get_secret(SecretId, VersionStage):
            if VersionStage == "AWSCURRENT":
                return {"SecretString": '{"token": "current-token"}'}
            elif VersionStage == "AWSPENDING":
                raise ValueError("Some other error")

        mock_secrets.get_secret_value.side_effect = mock_get_secret
        mock_secrets.exceptions.ResourceNotFoundException = KeyError

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123:secret:test"},
            ),
            patch("gco.services.auth_middleware.get_secrets_client", return_value=mock_secrets),
        ):
            _refresh_cache()
            import gco.services.auth_middleware as auth_module

            assert "current-token" in auth_module._cached_tokens

    def test_refresh_cache_retains_previous_key_after_rotation(self):
        """A refreshed verifier accepts a warm signer's key during fixed overlap."""
        import gco.services.auth_middleware as auth_module
        from gco.services.auth_middleware import _refresh_cache

        mock_secrets = MagicMock()
        rotation_completed = 1_700_000_000.0
        mock_secrets.describe_secret.return_value = {
            "LastRotatedDate": datetime.fromtimestamp(rotation_completed, UTC)
        }

        def mock_get_secret(SecretId, VersionStage):
            del SecretId
            tokens = {
                "AWSCURRENT": "new-current-token",
                "AWSPREVIOUS": "former-current-token",
            }
            if VersionStage in tokens:
                return {"SecretString": f'{{"token": "{tokens[VersionStage]}"}}'}
            raise mock_secrets.exceptions.ResourceNotFoundException()

        mock_secrets.get_secret_value.side_effect = mock_get_secret
        mock_secrets.exceptions.ResourceNotFoundException = type(
            "ResourceNotFoundException", (Exception,), {}
        )

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123:secret:test"},
            ),
            patch("gco.services.auth_middleware.get_secrets_client", return_value=mock_secrets),
            patch(
                "gco.services.auth_middleware.time.time",
                return_value=rotation_completed + 1,
            ),
        ):
            assert _refresh_cache() is True

        assert auth_module._cached_tokens == {
            "new-current-token",
            "former-current-token",
        }
        assert auth_module._token_expirations == {
            "former-current-token": rotation_completed + auth_module.CACHE_MAX_STALE_SECONDS
        }
        mock_secrets.describe_secret.assert_called_once_with(
            SecretId="arn:aws:secretsmanager:us-east-1:123:secret:test"
        )
        requested_stages = [
            call.kwargs["VersionStage"] for call in mock_secrets.get_secret_value.call_args_list
        ]
        assert requested_stages == ["AWSCURRENT", "AWSPENDING", "AWSPREVIOUS"]

    def test_previous_key_expires_despite_successful_refreshes(self):
        """Repeated refreshes cannot renew AWSPREVIOUS beyond rotation overlap."""
        import gco.services.auth_middleware as auth_module
        from gco.services.auth_middleware import _refresh_cache

        mock_secrets = MagicMock()
        rotation_completed = 1_700_000_000.0
        mock_secrets.describe_secret.return_value = {
            "LastRotatedDate": datetime.fromtimestamp(rotation_completed, UTC)
        }

        def mock_get_secret(SecretId, VersionStage):
            del SecretId
            if VersionStage == "AWSCURRENT":
                return {"SecretString": '{"token": "new-current-token"}'}
            if VersionStage == "AWSPREVIOUS":
                return {"SecretString": '{"token": "former-current-token"}'}
            raise mock_secrets.exceptions.ResourceNotFoundException()

        mock_secrets.get_secret_value.side_effect = mock_get_secret
        mock_secrets.exceptions.ResourceNotFoundException = type(
            "ResourceNotFoundException", (Exception,), {}
        )
        secret_arn = "arn:aws:secretsmanager:us-east-1:123:secret:test"
        deadline = rotation_completed + auth_module.CACHE_MAX_STALE_SECONDS

        with (
            patch.dict("os.environ", {"AUTH_SECRET_ARN": secret_arn}),
            patch("gco.services.auth_middleware.get_secrets_client", return_value=mock_secrets),
            patch("gco.services.auth_middleware.time.time", return_value=deadline - 1),
        ):
            assert _refresh_cache() is True
            assert _refresh_cache() is True
            assert get_valid_tokens() == {"new-current-token", "former-current-token"}

        assert auth_module._token_expirations["former-current-token"] == deadline

        with patch("gco.services.auth_middleware.time.time", return_value=deadline + 1):
            assert get_valid_tokens() == {"new-current-token"}

    def test_previous_key_requires_rotation_completion_metadata(self):
        """Missing LastRotatedDate fails closed for AWSPREVIOUS only."""
        import gco.services.auth_middleware as auth_module
        from gco.services.auth_middleware import _refresh_cache

        mock_secrets = MagicMock()
        mock_secrets.describe_secret.return_value = {}

        def mock_get_secret(SecretId, VersionStage):
            del SecretId
            if VersionStage == "AWSCURRENT":
                return {"SecretString": '{"token": "current-token"}'}
            if VersionStage == "AWSPREVIOUS":
                return {"SecretString": '{"token": "previous-token"}'}
            raise mock_secrets.exceptions.ResourceNotFoundException()

        mock_secrets.get_secret_value.side_effect = mock_get_secret
        mock_secrets.exceptions.ResourceNotFoundException = type(
            "ResourceNotFoundException", (Exception,), {}
        )

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123:secret:test"},
            ),
            patch("gco.services.auth_middleware.get_secrets_client", return_value=mock_secrets),
        ):
            assert _refresh_cache() is True

        assert auth_module._cached_tokens == {"current-token"}
        assert auth_module._token_expirations == {}

    def test_refresh_cache_outer_exception(self):
        """Test _refresh_cache handles outer exception gracefully."""
        from gco.services.auth_middleware import _refresh_cache

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123:secret:test"},
            ),
            patch(
                "gco.services.auth_middleware.get_secrets_client",
                side_effect=Exception("Client creation failed"),
            ),
        ):
            _refresh_cache()

    def test_middleware_503_when_secret_configured_but_load_fails(self):
        """Test middleware returns 503 when secret is configured but can't be loaded."""
        from fastapi import FastAPI

        from gco.services.auth_middleware import AuthenticationMiddleware

        app = FastAPI()
        app.add_middleware(AuthenticationMiddleware)

        @app.post("/api/v1/test")
        async def test_endpoint():
            return {"status": "ok"}

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123:secret:test"},
            ),
            patch("gco.services.auth_middleware.get_valid_tokens_async", return_value=set()),
        ):
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post("/api/v1/test")
            assert response.status_code == 503

    def test_middleware_logs_client_ip_unknown(self):
        """Test middleware handles missing client IP gracefully."""
        from fastapi import FastAPI

        from gco.services.auth_middleware import AuthenticationMiddleware

        app = FastAPI()
        app.add_middleware(AuthenticationMiddleware)

        @app.post("/api/v1/test")
        async def test_endpoint():
            return {"status": "ok"}

        with (
            patch("gco.services.auth_middleware.get_valid_tokens_async", return_value={"valid"}),
            patch("gco.services.auth_middleware.logger") as mock_logger,
        ):
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post(
                "/api/v1/test",
                headers=_signed_headers("invalid-key", "POST", "/api/v1/test"),
            )
            assert response.status_code == 403
            mock_logger.warning.assert_called()


# =============================================================================
# Bounded stale cache and refresh-throttle tests
# =============================================================================


class TestAuthMiddlewareStaleCacheFallback:
    """Tests for bounded stale-key use when Secrets Manager is unavailable."""

    def test_returns_bounded_stale_keys_without_extending_their_age(self):
        """A failed refresh preserves, but does not make stale keys younger."""
        import gco.services.auth_middleware as auth_module

        now = time.monotonic()
        original_refresh = now - auth_module.CACHE_TTL_SECONDS - 1
        auth_module._cached_tokens = {"stale-key"}
        auth_module._cache_timestamp = original_refresh
        auth_module._last_successful_refresh = original_refresh
        auth_module._last_refresh_attempt = 0.0

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123:secret:test"},
            ),
            patch(
                "gco.services.auth_middleware.get_secrets_client",
                side_effect=Exception("SM unavailable"),
            ),
        ):
            assert get_valid_tokens() == {"stale-key"}

        assert auth_module._last_successful_refresh == original_refresh
        assert auth_module._cache_timestamp == original_refresh
        assert auth_module._last_refresh_attempt >= now

    def test_refresh_failure_is_throttled(self):
        """Repeated requests within CACHE_RETRY_SECONDS do not hammer Secrets Manager."""
        import gco.services.auth_middleware as auth_module

        now = time.monotonic()
        auth_module._cached_tokens = {"stale-key"}
        auth_module._cache_timestamp = now - auth_module.CACHE_TTL_SECONDS - 1
        auth_module._last_successful_refresh = auth_module._cache_timestamp
        auth_module._last_refresh_attempt = now

        # A secret is configured, so only the retry interval holds the refresh back.
        with (
            patch.dict("os.environ", {"AUTH_SECRET_ARN": _SECRET_ID}),
            patch("gco.services.auth_middleware._refresh_cache") as refresh,
        ):
            assert get_valid_tokens() == {"stale-key"}

        refresh.assert_not_called()

    def test_keys_older_than_max_stale_age_are_rejected(self):
        """A cached key cannot fail open beyond CACHE_MAX_STALE_SECONDS."""
        import gco.services.auth_middleware as auth_module

        now = time.monotonic()
        auth_module._cached_tokens = {"expired-key"}
        auth_module._cache_timestamp = now - auth_module.CACHE_MAX_STALE_SECONDS - 1
        auth_module._last_successful_refresh = auth_module._cache_timestamp
        auth_module._last_refresh_attempt = now

        assert get_valid_tokens() == set()

    def test_successful_refresh_replaces_keys_and_monotonic_timestamps(self):
        """A successful refresh replaces old keys and records monotonic timing state."""
        import gco.services.auth_middleware as auth_module
        from gco.services.auth_middleware import _refresh_cache

        auth_module._cached_tokens = {"old-key"}
        before = time.monotonic()
        mock_secrets = MagicMock()

        def mock_get(SecretId, VersionStage):
            if VersionStage == "AWSCURRENT":
                return {"SecretString": '{"token": "new-key"}'}
            raise mock_secrets.exceptions.ResourceNotFoundException()

        mock_secrets.get_secret_value.side_effect = mock_get
        mock_secrets.exceptions.ResourceNotFoundException = type(
            "ResourceNotFoundException", (Exception,), {}
        )

        with (
            patch.dict(
                "os.environ",
                {"AUTH_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123:secret:test"},
            ),
            patch("gco.services.auth_middleware.get_secrets_client", return_value=mock_secrets),
        ):
            assert _refresh_cache() is True

        assert auth_module._cached_tokens == {"new-key"}
        assert auth_module._last_successful_refresh >= before
        assert auth_module._last_refresh_attempt == auth_module._last_successful_refresh
        assert auth_module._cache_timestamp == auth_module._last_successful_refresh


# =============================================================================
# The key refresh runs off the event loop, one refresh at a time
# =============================================================================

_PROTECTED = "/api/v1/manifests"
_ACCEPTED = (200, {"success": True})
_FORBIDDEN = (403, {"detail": "Forbidden - requests must come through authenticated API Gateway"})
_KEYS_UNAVAILABLE = (503, {"detail": "Service temporarily unavailable - authentication error"})
_NOT_CONFIGURED = (503, {"detail": "Service unavailable - authentication not configured"})

_INSIDE_GRACE = auth_module.CACHE_TTL_SECONDS + 1
_PAST_GRACE = auth_module.CACHE_MAX_STALE_SECONDS + 1
#: Set in a test's own context; a refresh thread sees it only if it runs in a copy.
_REQUEST_MARK: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_mark", default=None
)


def _outage() -> ConnectTimeoutError:
    """What botocore raises once a read has timed out on every attempt."""
    return ConnectTimeoutError(endpoint_url="https://secretsmanager.invalid")


class _ResourceNotFound(Exception):
    """Secrets Manager's answer for a version stage the secret does not have."""


class _SlowSecretsManager:
    """A Secrets Manager whose AWSCURRENT read can be held open, failed and counted.

    After :meth:`hold`, the next AWSCURRENT read sets ``entered`` and waits, in
    the thread that makes it, until :meth:`release`. Every AWSCURRENT read
    raises ``fail_with`` when it is set and runs ``on_read`` first (to move a
    clock, or to look at the thread's context). AWSPENDING and AWSPREVIOUS do
    not exist, so one refresh reads the three stages in order.
    """

    def __init__(self) -> None:
        self.token = "new-key"
        self.reads: list[str] = []
        self.entered = threading.Event()
        self.held_too_long = False
        self.fail_with: Exception | None = None
        self.on_read: Callable[[], None] | None = None
        self.exceptions = SimpleNamespace(ResourceNotFoundException=_ResourceNotFound)
        self._released = threading.Event()
        self._released.set()

    def hold(self) -> None:
        self._released.clear()

    def release(self) -> None:
        self._released.set()

    @property
    def refreshes(self) -> int:
        """How many refreshes read the keys; each one reads AWSCURRENT first."""
        return self.reads.count("AWSCURRENT")

    def get_secret_value(self, **request: str) -> dict[str, str]:
        stage = request["VersionStage"]
        self.reads.append(stage)
        if stage != "AWSCURRENT":
            raise _ResourceNotFound(stage)
        self.entered.set()
        if not self._released.wait(_HANG_GUARD_SECONDS):
            self.held_too_long = True
        if self.on_read is not None:
            self.on_read()
        if self.fail_with is not None:
            raise self.fail_with
        return {"SecretString": json.dumps({"token": self.token})}


class _ClaimSpy:
    """Counts the callers that have reached the key cache (``_claim_refresh``)."""

    def __init__(self, claim: Callable[[], Any]) -> None:
        self._claim = claim
        self._count = 0
        self._changed = threading.Condition()

    def __call__(self) -> Any:
        outcome = self._claim()
        with self._changed:
            self._count += 1
            self._changed.notify_all()
        return outcome

    def wait_for(self, count: int) -> bool:
        """Block until ``count`` callers have reached the cache; run it in a thread."""
        with self._changed:
            return self._changed.wait_for(lambda: self._count >= count, _HANG_GUARD_SECONDS)


class _Clock:
    """A monotonic clock that moves only when a test moves it."""

    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _UnstartableThread:
    """A ``threading.Thread`` the interpreter has no room for."""

    def __init__(self, **_settings: Any) -> None:
        pass

    def start(self) -> None:
        raise RuntimeError("can't start new thread")


@pytest.fixture
def slow_secrets(monkeypatch: pytest.MonkeyPatch):
    """A configured secret, read through a :class:`_SlowSecretsManager`.

    At teardown the read is released and a refresh that still runs is waited
    for, so it cannot fill the next test's cache.
    """
    secrets_manager = _SlowSecretsManager()
    monkeypatch.setenv("AUTH_SECRET_ARN", _SECRET_ID)
    monkeypatch.delenv("GCO_DEV_MODE", raising=False)
    monkeypatch.setattr(auth_module, "get_secrets_client", lambda: secrets_manager)
    yield secrets_manager
    secrets_manager.release()
    running = auth_module._refresh_in_flight
    if running is not None:
        running.result(timeout=_HANG_GUARD_SECONDS)
    assert not secrets_manager.held_too_long, "a key read was held for the whole hang guard"


@pytest.fixture
def claims(monkeypatch: pytest.MonkeyPatch) -> _ClaimSpy:
    """Count the callers that reach the key cache, in any thread."""
    spy = _ClaimSpy(auth_module._claim_refresh)
    monkeypatch.setattr(auth_module, "_claim_refresh", spy)
    return spy


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Drive the middleware's monotonic clock; its wall clock stays real."""
    clock = _Clock(10_000.0)
    monkeypatch.setattr(auth_module, "time", SimpleNamespace(monotonic=clock, time=time.time))
    monkeypatch.setattr(auth_module, "CACHE_RETRY_SECONDS", 5.0)
    return clock


def _seed_keys(*keys: str, age: float) -> None:
    """Cache ``keys`` as read ``age`` seconds ago by the last attempt, on the module's clock."""
    read_at = auth_module.time.monotonic() - age
    auth_module._cached_tokens = set(keys)
    auth_module._token_expirations = {}
    auth_module._cache_timestamp = read_at
    auth_module._last_successful_refresh = read_at
    auth_module._last_refresh_attempt = read_at


def _signed(signing_key: str) -> dict[str, str]:
    return _signed_headers(signing_key, "POST", _PROTECTED)


async def _until(event: threading.Event) -> None:
    """Wait, without holding the loop, until another thread sets ``event``."""
    assert await asyncio.to_thread(event.wait, _HANG_GUARD_SECONDS)


async def _until_claims(spy: _ClaimSpy, count: int) -> None:
    """Wait, without holding the loop, until ``count`` callers have reached the key cache."""
    assert await asyncio.to_thread(spy.wait_for, count)


class TestKeyRefreshOffTheEventLoop:
    """The middleware reads the keys in a thread of its own, one refresh at a time.

    The request that finds the keys due starts the refresh, the requests that
    arrive while it runs wait for it, and the event loop serves meanwhile.
    Every wait here is on an event, so no assertion depends on how fast the
    runner is.
    """

    async def test_a_held_refresh_does_not_hold_up_a_probe_on_the_same_loop(
        self, app_with_middleware, slow_secrets
    ):
        """/healthz is answered while the refresh a signed request started still waits.

        With the refresh on the loop, the probe waited for it: 5.85 s behind a
        Secrets Manager that takes 2 s per call, and about 11 s per attempt
        behind an unreachable one.
        """
        slow_secrets.hold()
        signed = asyncio.create_task(
            _asgi_request(app_with_middleware, "POST", _PROTECTED, _signed("new-key"))
        )
        await _until(slow_secrets.entered)

        probe = await asyncio.wait_for(
            _asgi_request(app_with_middleware, "GET", "/healthz"), _HANG_GUARD_SECONDS
        )

        assert probe == (200, {"status": "ok"})
        assert not signed.done()
        slow_secrets.release()
        assert await asyncio.wait_for(signed, _HANG_GUARD_SECONDS) == _ACCEPTED

    async def test_requests_that_arrive_during_a_refresh_share_it(
        self, app_with_middleware, slow_secrets, claims
    ):
        """Five concurrent requests make one refresh: one set of Secrets Manager reads."""
        slow_secrets.hold()
        requests = [
            asyncio.create_task(
                _asgi_request(app_with_middleware, "POST", _PROTECTED, _signed("new-key"))
            )
            for _ in range(5)
        ]
        # All five reach the keys while the first one's read is still held.
        await _until_claims(claims, 5)
        slow_secrets.release()

        answers = await asyncio.wait_for(asyncio.gather(*requests), _HANG_GUARD_SECONDS)

        assert answers == [_ACCEPTED] * 5
        assert slow_secrets.reads == ["AWSCURRENT", "AWSPENDING", "AWSPREVIOUS"]

    def test_the_retry_interval_counts_from_the_end_of_a_failed_attempt(
        self, slow_secrets, fake_clock
    ):
        """An attempt that outlasts the interval does not let the next caller retry at once."""
        slow_secrets.fail_with = _outage()
        # Three tries that time out take about 11 seconds.
        slow_secrets.on_read = lambda: fake_clock.advance(11.0)
        started = fake_clock.now

        assert get_valid_tokens() == set()
        assert auth_module._last_refresh_attempt == started + 11.0

        fake_clock.advance(4.5)
        assert get_valid_tokens() == set()
        assert slow_secrets.refreshes == 1

        fake_clock.advance(0.5)
        assert get_valid_tokens() == set()
        assert slow_secrets.refreshes == 2

    async def test_an_outage_costs_one_attempt_per_retry_interval(
        self, app_with_middleware, slow_secrets, fake_clock
    ):
        """However many requests arrive, and with every one served from the stale keys."""
        slow_secrets.fail_with = _outage()
        slow_secrets.on_read = lambda: fake_clock.advance(11.0)
        _seed_keys("stale-key", age=_INSIDE_GRACE)

        for _ in range(10):
            answer = await _asgi_request(
                app_with_middleware, "POST", _PROTECTED, _signed("stale-key")
            )
            assert answer == _ACCEPTED
        assert slow_secrets.refreshes == 1

        fake_clock.advance(5.0)
        answer = await _asgi_request(app_with_middleware, "POST", _PROTECTED, _signed("stale-key"))

        assert answer == _ACCEPTED
        assert slow_secrets.refreshes == 2

    @pytest.mark.parametrize("accessor", ["get_valid_tokens", "get_valid_tokens_async"])
    @pytest.mark.parametrize(
        ("cached_age", "attempted_ago", "read_fails", "expected_keys", "expected_refreshes"),
        [
            pytest.param(0.0, 0.0, True, {"cached-key"}, 0, id="valid cache"),
            pytest.param(
                _INSIDE_GRACE, _INSIDE_GRACE, True, {"cached-key"}, 1, id="stale, read fails"
            ),
            pytest.param(
                _INSIDE_GRACE, _INSIDE_GRACE, False, {"new-key"}, 1, id="stale, read succeeds"
            ),
            pytest.param(_INSIDE_GRACE, 0.0, True, {"cached-key"}, 0, id="stale, retry not due"),
            pytest.param(_PAST_GRACE, _PAST_GRACE, True, set(), 1, id="past grace, read fails"),
            pytest.param(None, None, True, set(), 1, id="no cache, read fails"),
            pytest.param(None, None, False, {"new-key"}, 1, id="no cache, read succeeds"),
        ],
    )
    async def test_both_accessors_give_the_keys_each_state_gave_before(
        self,
        slow_secrets,
        accessor,
        cached_age,
        attempted_ago,
        read_fails,
        expected_keys,
        expected_refreshes,
    ):
        """Valid, stale and missing caches; reads that fail or succeed; a retry not yet due."""
        if cached_age is not None:
            _seed_keys("cached-key", age=cached_age)
            auth_module._last_refresh_attempt = time.monotonic() - attempted_ago
        slow_secrets.fail_with = _outage() if read_fails else None

        if accessor == "get_valid_tokens":
            keys = get_valid_tokens()
        else:
            keys = await get_valid_tokens_async()

        assert keys == expected_keys
        assert slow_secrets.refreshes == expected_refreshes

    @pytest.mark.parametrize(
        ("cached_age", "read_fails", "signing_key", "expected"),
        [
            pytest.param(0.0, True, "cached-key", _ACCEPTED, id="valid cache"),
            pytest.param(_INSIDE_GRACE, True, "cached-key", _ACCEPTED, id="stale, read fails"),
            pytest.param(_INSIDE_GRACE, False, "new-key", _ACCEPTED, id="stale, new key"),
            pytest.param(_INSIDE_GRACE, False, "cached-key", _FORBIDDEN, id="stale, dropped key"),
            pytest.param(_PAST_GRACE, True, "cached-key", _KEYS_UNAVAILABLE, id="past grace"),
            pytest.param(None, True, "new-key", _KEYS_UNAVAILABLE, id="no cache, read fails"),
            pytest.param(None, False, "new-key", _ACCEPTED, id="no cache, read succeeds"),
        ],
    )
    async def test_each_state_gets_the_answer_it_got_before(
        self, app_with_middleware, slow_secrets, cached_age, read_fails, signing_key, expected
    ):
        """The middleware's status and body for each cache state, through the real key path."""
        if cached_age is not None:
            _seed_keys("cached-key", age=cached_age)
        slow_secrets.fail_with = _outage() if read_fails else None

        answer = await _asgi_request(app_with_middleware, "POST", _PROTECTED, _signed(signing_key))

        assert answer == expected

    @pytest.mark.parametrize(
        ("dev_mode", "expected"),
        [
            pytest.param("", _NOT_CONFIGURED, id="fail closed"),
            pytest.param("true", _ACCEPTED, id="dev mode"),
        ],
    )
    async def test_without_a_secret_nothing_is_read(
        self, app_with_middleware, slow_secrets, monkeypatch, dev_mode, expected
    ):
        """No AUTH_SECRET_ARN: a 503, or the explicit GCO_DEV_MODE bypass, and no refresh."""
        monkeypatch.delenv("AUTH_SECRET_ARN")
        monkeypatch.setenv("GCO_DEV_MODE", dev_mode)

        answer = await _asgi_request(app_with_middleware, "POST", _PROTECTED)

        assert answer == expected
        assert slow_secrets.reads == []
        assert auth_module._refresh_in_flight is None

    async def test_requests_during_a_refresh_are_answered_from_its_result(
        self, app_with_middleware, slow_secrets, claims
    ):
        """They wait for it, as they queued behind it on the blocked loop before.

        The key the refresh brings in authenticates the request that arrived
        while it ran, and the stale key the refresh dropped no longer
        authenticates the request that started it.
        """
        _seed_keys("old-key", age=_INSIDE_GRACE)
        slow_secrets.hold()
        started_it = asyncio.create_task(
            _asgi_request(app_with_middleware, "POST", _PROTECTED, _signed("old-key"))
        )
        await _until(slow_secrets.entered)
        arrived_during = asyncio.create_task(
            _asgi_request(app_with_middleware, "POST", _PROTECTED, _signed("new-key"))
        )
        await _until_claims(claims, 2)
        slow_secrets.release()

        assert await asyncio.wait_for(started_it, _HANG_GUARD_SECONDS) == _FORBIDDEN
        assert await asyncio.wait_for(arrived_during, _HANG_GUARD_SECONDS) == _ACCEPTED
        assert slow_secrets.refreshes == 1

    async def test_requests_during_a_failing_refresh_with_no_keys_fail_closed(
        self, app_with_middleware, slow_secrets, claims
    ):
        """With nothing cached, the requests that waited for a failed read get the 503."""
        slow_secrets.fail_with = _outage()
        slow_secrets.hold()
        requests = [
            asyncio.create_task(
                _asgi_request(app_with_middleware, "POST", _PROTECTED, _signed("new-key"))
            )
            for _ in range(3)
        ]
        await _until_claims(claims, 3)
        slow_secrets.release()

        answers = await asyncio.wait_for(asyncio.gather(*requests), _HANG_GUARD_SECONDS)

        assert answers == [_KEYS_UNAVAILABLE] * 3
        assert slow_secrets.refreshes == 1

    async def test_the_request_that_started_a_refresh_going_away_does_not_cancel_it(
        self, slow_secrets, claims
    ):
        """A cancelled waiter, the starter included, leaves the refresh to the others."""
        slow_secrets.hold()
        starter = asyncio.create_task(get_valid_tokens_async())
        await _until(slow_secrets.entered)
        waiter = asyncio.create_task(get_valid_tokens_async())
        await _until_claims(claims, 2)

        starter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starter
        slow_secrets.release()

        assert await asyncio.wait_for(waiter, _HANG_GUARD_SECONDS) == {"new-key"}
        assert slow_secrets.refreshes == 1

    async def test_get_valid_tokens_waits_for_the_refresh_the_middleware_started(
        self, slow_secrets, claims
    ):
        """The synchronous accessor, in another thread, joins the refresh instead of reading."""
        slow_secrets.hold()
        started = asyncio.create_task(get_valid_tokens_async())
        await _until(slow_secrets.entered)
        in_a_thread = asyncio.create_task(asyncio.to_thread(get_valid_tokens))
        await _until_claims(claims, 2)
        slow_secrets.release()

        assert await asyncio.wait_for(in_a_thread, _HANG_GUARD_SECONDS) == {"new-key"}
        assert await asyncio.wait_for(started, _HANG_GUARD_SECONDS) == {"new-key"}
        assert slow_secrets.refreshes == 1

    async def test_a_caller_on_another_event_loop_waits_for_the_same_refresh(
        self, slow_secrets, claims
    ):
        """The refresh is no asyncio object, so any loop can wait for it (tests run several)."""
        slow_secrets.hold()
        started = asyncio.create_task(get_valid_tokens_async())
        await _until(slow_secrets.entered)
        on_another_loop = asyncio.create_task(
            asyncio.to_thread(asyncio.run, get_valid_tokens_async())
        )
        await _until_claims(claims, 2)
        slow_secrets.release()

        assert await asyncio.wait_for(on_another_loop, _HANG_GUARD_SECONDS) == {"new-key"}
        assert await asyncio.wait_for(started, _HANG_GUARD_SECONDS) == {"new-key"}
        assert slow_secrets.refreshes == 1

    async def test_the_refresh_runs_in_the_context_of_the_request_that_started_it(
        self, slow_secrets
    ):
        """So its log lines and spans carry that request's trace, as when it ran inside it."""
        seen: list[str | None] = []
        slow_secrets.on_read = lambda: seen.append(_REQUEST_MARK.get())
        _REQUEST_MARK.set("the-request")

        assert await get_valid_tokens_async() == {"new-key"}
        assert seen == ["the-request"]

    @pytest.mark.parametrize(
        ("read_fails", "signing_key", "expected"),
        [
            pytest.param(False, "new-key", _ACCEPTED, id="new key"),
            pytest.param(False, "old-key", _FORBIDDEN, id="dropped key"),
            pytest.param(True, "old-key", _ACCEPTED, id="read fails, stale key"),
        ],
    )
    async def test_a_refresh_thread_that_cannot_start_reads_the_keys_in_the_request(
        self, app_with_middleware, slow_secrets, monkeypatch, read_fails, signing_key, expected
    ):
        """With no room for a thread, the request reads the keys itself, as every request did.

        It gets the answer the refresh on the loop gave, not a 500, and its
        claim ends, so the next refresh that is due can be claimed.
        """
        monkeypatch.setattr(auth_module, "threading", SimpleNamespace(Thread=_UnstartableThread))
        _seed_keys("old-key", age=_INSIDE_GRACE)
        slow_secrets.fail_with = _outage() if read_fails else None

        with patch.object(auth_module.logger, "warning") as warning:
            answer = await _asgi_request(
                app_with_middleware, "POST", _PROTECTED, _signed(signing_key)
            )

        assert answer == expected
        assert slow_secrets.refreshes == 1
        assert auth_module._refresh_in_flight is None
        warning.assert_any_call(
            "No thread for the signing-key refresh; reading the keys on the event loop"
        )

    async def test_clearing_the_cache_during_a_refresh_waits_for_that_refresh(
        self, slow_secrets, claims
    ):
        """The next caller joins the running refresh, which fills the cleared cache."""
        slow_secrets.hold()
        first = asyncio.create_task(get_valid_tokens_async())
        await _until(slow_secrets.entered)
        clear_token_cache()
        second = asyncio.create_task(get_valid_tokens_async())
        await _until_claims(claims, 2)
        slow_secrets.release()

        assert await asyncio.wait_for(first, _HANG_GUARD_SECONDS) == {"new-key"}
        assert await asyncio.wait_for(second, _HANG_GUARD_SECONDS) == {"new-key"}
        assert slow_secrets.refreshes == 1
        assert auth_module._cached_tokens == {"new-key"}
