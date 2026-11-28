"""
Extended tests for lambda/proxy-shared/proxy_utils.py, including the replay
rule: mutating methods are replayed only after the ALB's own 503 page (captured
byte for byte from a real load balancer), never after a target's 503, an ALB
502/504, or a transport failure. Read-only retries carry the envelope
`resign_headers` returns, checked against a nonce-checking fake of the
backend's auth middleware (503 then 200 returns 200, not the replay 403); the
mutating replay after the ALB's 503 stays byte-identical. Transport failures as
urllib3 raises them from the retries-disabled pool: refused, unresolvable,
reset, closed and truncated connections are retried for read-only methods and
end in 503, connect and read timeouts in 504, and a mutating request reports a
dropped connection after one attempt.

Covers the forward_request paths the base proxy suite doesn't reach:
transport failures as urllib3 raises them with retries disabled (timeouts →
504; refused, unresolvable, reset or truncated connections → 503; read-only
methods retried), unknown exceptions → 500 without retry, retryable statuses that
persist through every attempt, hop-by-hop header stripping in
_build_success_response, and body encoding (None vs string). Also
exercises get_secret_token's thread-safe caching and the stale-cache
fallback when Secrets Manager becomes unavailable, and the replay rule
for mutating methods: replayed only after the ALB's own 503 page
(LOAD_BALANCER_503_PAGE, captured byte for byte from a real load
balancer), never after a target's 503, an ALB 502/504, or a transport
failure.
"""

import hashlib
import hmac
import json
import socket
import time
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import pytest
import urllib3

from tests._lambda_imports import load_lambda_module


def _one_test_net_address(host, port, *args, **kwargs):
    """``socket.getaddrinfo`` for proxy tests: one documentation address, no DNS."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", port))]


@pytest.fixture(autouse=True)
def _hermetic_target_lookup(monkeypatch):
    """forward_request counts the target's addresses; keep that lookup off the network."""
    monkeypatch.setattr(socket, "getaddrinfo", _one_test_net_address)


@pytest.fixture
def proxy_module():
    """Import proxy_utils with mocked boto3 and env.

    Loaded via :func:`load_lambda_module` — see
    ``tests/_lambda_imports.py`` for the rationale.
    """
    with (
        patch("boto3.client") as mock_client,
        patch.dict(
            "os.environ",
            {
                "SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123:secret:test",
                "SECRET_CACHE_TTL_SECONDS": "300",
                "PROXY_MAX_RETRIES": "3",
                "PROXY_RETRY_BACKOFF_BASE": "0.001",
            },
        ),
    ):
        proxy_utils = load_lambda_module("proxy-shared", "proxy_utils", shared_dirs=["tls-shared"])

        proxy_utils._cached_secret = None
        proxy_utils._cache_timestamp = 0.0
        proxy_utils._last_successful_refresh = 0.0
        proxy_utils._last_refresh_attempt = 0.0

        mock_sm = mock_client.return_value
        mock_sm.get_secret_value.return_value = {
            "SecretString": json.dumps({"token": "test-token"})
        }
        yield proxy_utils, mock_sm


@pytest.fixture(
    params=["proxy-shared", "api-gateway-proxy", "regional-api-proxy"],
    ids=["shared", "global-deployment", "regional-deployment"],
)
def packaged_proxy_module(request):
    """Load every proxy helper copy that is packaged or used as its source."""
    with (
        patch("boto3.client"),
        patch("urllib3.PoolManager") as mock_pool_cls,
        patch.dict(
            "os.environ",
            {
                "PROXY_MAX_RETRIES": "3",
                "PROXY_RETRY_BACKOFF_BASE": "0.1",
            },
        ),
    ):
        module = load_lambda_module(request.param, "proxy_utils", shared_dirs=["tls-shared"])
        module._http = mock_pool_cls.return_value
        yield module


# The load balancer's own 503 page, byte for byte as a real Application Load
# Balancer with an empty target group served it (HTTP/1.1 503 Service
# Temporarily Unavailable, Server: awselb/2.0, Content-Type: text/html,
# Content-Length: 162). This is the only upstream answer a mutating request
# may be replayed after: the load balancer produces it before selecting a
# target, so the write never reached the backend.
LOAD_BALANCER_503_PAGE = (
    b"<html>\r\n"
    b"<head><title>503 Service Temporarily Unavailable</title></head>\r\n"
    b"<body>\r\n"
    b"<center><h1>503 Service Temporarily Unavailable</h1></center>\r\n"
    b"</body>\r\n"
    b"</html>\r\n"
)
LOAD_BALANCER_503_HEADERS = {
    "Server": "awselb/2.0",
    "Date": "Mon, 05 Oct 2026 01:06:47 GMT",
    "Content-Type": "text/html",
    "Content-Length": "162",
    "Connection": "keep-alive",
}
# nginx's default 503 page differs from the load balancer's by one line.
NGINX_503_PAGE = LOAD_BALANCER_503_PAGE.replace(
    b"</body>", b"<hr><center>nginx</center>\r\n</body>"
)


def _load_balancer_503(headers=None, data=LOAD_BALANCER_503_PAGE):
    response = MagicMock()
    response.status = 503
    response.headers = dict(LOAD_BALANCER_503_HEADERS) if headers is None else headers
    response.data = data
    return response


def _refused():
    return urllib3.exceptions.NewConnectionError(
        MagicMock(), "Failed to establish a new connection: [Errno 111] Connection refused"
    )


def _reset():
    return urllib3.exceptions.ProtocolError(
        "Connection aborted.", ConnectionResetError(104, "Connection reset by peer")
    )


def _target_response(status, data, headers=None):
    response = MagicMock()
    response.status = status
    response.headers = {"Server": "uvicorn", "Content-Type": "application/json"}
    if headers is not None:
        response.headers = headers
    response.data = data
    return response


class TestPackagedProxyHelperContract:
    """Keep URL encoding and request-budget behavior aligned in all copies."""

    def test_encodes_malformed_percent_and_repeated_query_values(self, packaged_proxy_module):
        url = packaged_proxy_module.build_target_url(
            "example.com/base/",
            "/valid/%2F/literal%/bad%2G space",
            {"tag": ["first value", "second&value"]},
        )

        assert url == (
            "https://example.com/base/valid/%2F/literal%25/bad%252G%20space"
            "?tag=first+value&tag=second%26value"
        )

    def test_retries_share_one_total_timeout(self, packaged_proxy_module):
        retryable_response = MagicMock()
        retryable_response.status = 503
        successful_response = MagicMock()
        successful_response.status = 200
        successful_response.headers = {}
        successful_response.data = b"OK"
        mock_http = MagicMock()
        mock_http.request.side_effect = [retryable_response, successful_response]

        with (
            patch.object(packaged_proxy_module, "_http", mock_http),
            patch.object(
                packaged_proxy_module.time,
                "monotonic",
                side_effect=[0.0, 0.0, 0.5, 0.75],
            ),
            patch.object(packaged_proxy_module.time, "sleep"),
        ):
            result = packaged_proxy_module.forward_request(
                "https://example.com/api", "GET", {}, None, timeout=2.0
            )

        assert result["statusCode"] == 200
        attempt_timeouts = [
            call.kwargs["timeout"].total for call in mock_http.request.call_args_list
        ]
        assert attempt_timeouts == pytest.approx([2.0, 1.25])

    @pytest.mark.parametrize(
        "target_url",
        [
            "http://example.com/api",
            "https://example.com:8443/api",
        ],
    )
    def test_rejects_plaintext_and_non_443_targets(self, packaged_proxy_module, target_url):
        with pytest.raises(ValueError, match="Backend proxy targets must use HTTPS on port 443"):
            packaged_proxy_module.forward_request(target_url, "GET", {}, None)

    def test_mutating_requests_replay_only_the_load_balancers_own_503(self, packaged_proxy_module):
        """Every packaged copy carries the same narrow exception to the no-replay rule."""
        module = packaged_proxy_module
        load_balancer_503 = _load_balancer_503()
        target_503 = _target_response(503, b'{"detail":"not ready"}')
        created = _target_response(201, b'{"id":"1"}')
        mock_http = MagicMock()
        mock_http.request.side_effect = [load_balancer_503, target_503, created]

        with patch.object(module, "_http", mock_http), patch.object(module.time, "sleep"):
            # Load balancer 503 → replayed once → the target's 503 is relayed.
            replayed = module.forward_request("https://example.com/api", "POST", {}, "{}")
            assert mock_http.request.call_count == 2
            # A target answered 201 on the only attempt.
            relayed = module.forward_request("https://example.com/api", "POST", {}, "{}")
            assert mock_http.request.call_count == 3

        assert replayed["statusCode"] == 503
        assert replayed["body"] == '{"detail":"not ready"}'
        load_balancer_503.release_conn.assert_called_once()
        target_503.release_conn.assert_not_called()
        assert relayed["statusCode"] == 201


class TestForwardRequestTimeout:
    """Tests for forward_request timeout handling."""

    def test_timeout_returns_504(self, proxy_module):
        """TimeoutError should result in 504 after retries."""
        pu, _ = proxy_module

        mock_http = MagicMock()
        mock_http.request.side_effect = urllib3.exceptions.TimeoutError("timed out")

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "GET", {}, None, timeout=1.0)

        assert result["statusCode"] == 504
        body = json.loads(result["body"])
        assert "Gateway timeout" in body["error"]

    def test_retry_attempts_share_one_total_budget(self, proxy_module):
        """Each retry receives only the time remaining from the original budget."""
        pu, _ = proxy_module
        mock_http = MagicMock()
        mock_http.request.side_effect = urllib3.exceptions.TimeoutError("timed out")

        with (
            patch.object(pu, "_http", mock_http),
            patch.object(pu.time, "monotonic", side_effect=[0.0, 0.0, 0.6, 0.6, 1.0]),
            patch.object(pu.time, "sleep"),
        ):
            result = pu.forward_request("https://example.com/api", "GET", {}, None, timeout=1.0)

        assert result["statusCode"] == 504
        assert mock_http.request.call_count == 2
        attempt_timeouts = [
            call.kwargs["timeout"].total for call in mock_http.request.call_args_list
        ]
        assert attempt_timeouts == pytest.approx([1.0, 0.4])

    def test_connection_error_returns_503(self, proxy_module):
        """A refused connection is retried, then a 503 after the attempt budget."""
        pu, _ = proxy_module

        mock_http = MagicMock()
        mock_http.request.side_effect = _refused()

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 503
        body = json.loads(result["body"])
        assert "Service unavailable" in body["error"]
        assert mock_http.request.call_count == pu._MAX_RETRIES


class TestTransportFailuresWithRetriesDisabled:
    """The errors urllib3 raises from the backend pool, which has retries off.

    Before, only TimeoutError (and an impossible MaxRetryError) counted as a
    transport failure: a reset or aborted connection was a 500 with no retry
    even for GET, and a refused connection read as a 504 "Gateway timeout".
    """

    @pytest.mark.parametrize(
        ("error", "status", "label"),
        [
            (_refused(), 503, "Service unavailable"),
            (
                urllib3.exceptions.NameResolutionError(
                    "alb.example", MagicMock(), OSError("no such host")
                ),
                503,
                "Service unavailable",
            ),
            (_reset(), 503, "Service unavailable"),
            (
                urllib3.exceptions.ProtocolError(
                    "Connection aborted.",
                    ConnectionError("Remote end closed connection without response"),
                ),
                503,
                "Service unavailable",
            ),
            (
                urllib3.exceptions.ProtocolError(
                    "Connection broken: IncompleteRead(5 bytes read, 95 more expected)",
                    ValueError("incomplete read"),
                ),
                503,
                "Service unavailable",
            ),
            (
                urllib3.exceptions.ConnectTimeoutError(MagicMock(), "Connection timed out"),
                504,
                "Gateway timeout",
            ),
            (
                urllib3.exceptions.ReadTimeoutError(MagicMock(), "https://x", "Read timed out."),
                504,
                "Gateway timeout",
            ),
        ],
    )
    def test_read_only_requests_retry_then_map_by_failure_type(
        self, proxy_module, error, status, label
    ):
        pu, _ = proxy_module
        mock_http = MagicMock()
        mock_http.request.side_effect = error

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep"):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == status
        assert json.loads(result["body"]) == {
            "error": label,
            "message": f"Upstream failed after {pu._MAX_RETRIES} attempt(s)",
        }
        assert mock_http.request.call_count == pu._MAX_RETRIES

    def test_a_reset_connection_is_retried_to_success(self, proxy_module):
        pu, _ = proxy_module
        mock_http = MagicMock()
        mock_http.request.side_effect = [_reset(), _target_response(200, b'{"ok":true}')]

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep"):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 200
        assert mock_http.request.call_count == 2

    @pytest.mark.parametrize("error", [_reset(), _refused()])
    def test_mutating_requests_report_a_dropped_connection_unreplayed(self, proxy_module, error):
        """The write may have been applied, so it is a 503 after one attempt."""
        pu, _ = proxy_module
        mock_http = MagicMock()
        mock_http.request.side_effect = error

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep") as sleep:
            result = pu.forward_request("https://example.com/api", "POST", {}, "{}")

        assert result["statusCode"] == 503
        assert json.loads(result["body"])["message"] == "Upstream failed after 1 attempt(s)"
        assert mock_http.request.call_count == 1
        sleep.assert_not_called()

    def test_the_last_failure_decides_the_status(self, proxy_module):
        pu, _ = proxy_module
        mock_http = MagicMock()
        mock_http.request.side_effect = [
            _refused(),
            _reset(),
            urllib3.exceptions.ReadTimeoutError(MagicMock(), "https://x", "Read timed out."),
        ]

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep"):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 504


class TestForwardRequestUnknownException:
    """Tests for forward_request unknown exception handling."""

    def test_unknown_exception_returns_500_no_retry(self, proxy_module):
        """Unknown exceptions should return 500 immediately without retry."""
        pu, _ = proxy_module

        mock_http = MagicMock()
        mock_http.request.side_effect = RuntimeError("Unexpected crash")

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 500
        body = json.loads(result["body"])
        assert "Internal server error" in body["error"]
        # Should only be called once (no retry)
        assert mock_http.request.call_count == 1


class TestForwardRequestRetryableStatus:
    """Tests for retryable status code handling."""

    def test_502_retries_then_returns_last_response(self, proxy_module):
        """502 should retry and return the last response on exhaustion."""
        pu, _ = proxy_module

        mock_response = MagicMock()
        mock_response.status = 502
        mock_response.headers = {}
        mock_response.data = b'{"error": "Bad Gateway"}'

        mock_http = MagicMock()
        mock_http.request.return_value = mock_response

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 502
        assert mock_http.request.call_count == 3  # 3 retries

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_mutating_methods_never_retry(self, proxy_module, method):
        """A target's transient response cannot replay a potentially mutating request."""
        pu, _ = proxy_module
        response = MagicMock(status=503, headers={}, data=b"unavailable")
        mock_http = MagicMock()
        mock_http.request.return_value = response

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request(
                "https://example.com/api", method, {}, '{"operation":"mutate"}'
            )

        assert result["statusCode"] == 503
        assert mock_http.request.call_count == 1
        response.release_conn.assert_not_called()

    @pytest.mark.parametrize("status", [429, 502, 504])
    def test_mutating_methods_relay_other_retryable_statuses_unreplayed(self, proxy_module, status):
        """502/504/429 are produced after a target was handed the request."""
        pu, _ = proxy_module
        response = MagicMock(
            status=status, headers={"Server": "awselb/2.0"}, data=b"<html>gateway</html>"
        )
        mock_http = MagicMock()
        mock_http.request.return_value = response

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "POST", {}, "{}")

        assert result["statusCode"] == status
        assert mock_http.request.call_count == 1
        response.release_conn.assert_not_called()


class TestIsLoadBalancer503:
    """Only the load balancer's fixed 503 page classifies as load-balancer-generated."""

    def test_real_page_with_load_balancer_server_header(self, proxy_module):
        pu, _ = proxy_module
        assert len(LOAD_BALANCER_503_PAGE) == 162
        assert pu._is_load_balancer_503(_load_balancer_503()) is True

    @pytest.mark.parametrize("server_value", ["awselb/2.0", "AWSELB/2.0", " awselb/2.0 "])
    def test_server_header_value_is_matched_case_insensitively(self, proxy_module, server_value):
        pu, _ = proxy_module
        response = _load_balancer_503(headers={"server": server_value})
        assert pu._is_load_balancer_503(response) is True

    def test_page_without_server_header_still_classifies(self, proxy_module):
        """Operators can disable the Server header on the listener."""
        pu, _ = proxy_module
        response = _load_balancer_503(headers={"Content-Type": "text/html"})
        assert pu._is_load_balancer_503(response) is True

    def test_headers_that_are_not_a_mapping_are_ignored(self, proxy_module):
        pu, _ = proxy_module
        response = _load_balancer_503(headers=MagicMock())
        assert pu._is_load_balancer_503(response) is True

    @pytest.mark.parametrize("line_ending", [b"\n", b"\r\n"])
    @pytest.mark.parametrize("trailing_newline", [True, False])
    def test_page_line_endings_and_trailing_newline_are_tolerated(
        self, proxy_module, line_ending, trailing_newline
    ):
        pu, _ = proxy_module
        page = LOAD_BALANCER_503_PAGE.replace(b"\r\n", line_ending)
        if not trailing_newline:
            page = page.rstrip(b"\r\n")
        assert pu._is_load_balancer_503(_load_balancer_503(data=page)) is True

    @pytest.mark.parametrize("server_value", ["uvicorn", "nginx", "awselb/3.0", ""])
    def test_other_server_headers_fail_closed(self, proxy_module, server_value):
        pu, _ = proxy_module
        response = _load_balancer_503(headers={"Server": server_value})
        assert pu._is_load_balancer_503(response) is False

    def test_target_json_503_is_not_the_load_balancer(self, proxy_module):
        pu, _ = proxy_module
        response = _target_response(503, b'{"detail":"Manifest processor not ready"}')
        assert pu._is_load_balancer_503(response) is False

    def test_target_without_server_header_but_json_body_is_not_the_load_balancer(
        self, proxy_module
    ):
        """A Server: awselb/2.0 header alone never qualifies; the page does."""
        pu, _ = proxy_module
        response = _target_response(
            503, b'{"detail":"not ready"}', headers={"Server": "awselb/2.0"}
        )
        assert pu._is_load_balancer_503(response) is False

    def test_nginx_page_is_not_the_load_balancer(self, proxy_module):
        pu, _ = proxy_module
        response = _load_balancer_503(headers={}, data=NGINX_503_PAGE)
        assert pu._is_load_balancer_503(response) is False

    @pytest.mark.parametrize(
        "data",
        [
            b" " + LOAD_BALANCER_503_PAGE,
            LOAD_BALANCER_503_PAGE + b"<!-- x -->",
            LOAD_BALANCER_503_PAGE.replace(b"503", b"502"),
            b"",
        ],
        ids=["prefix", "suffix", "other-status-text", "empty"],
    )
    def test_anything_but_the_exact_page_is_not_the_load_balancer(self, proxy_module, data):
        pu, _ = proxy_module
        assert pu._is_load_balancer_503(_load_balancer_503(data=data)) is False

    @pytest.mark.parametrize("status", [200, 429, 502, 504])
    def test_other_statuses_never_classify(self, proxy_module, status):
        pu, _ = proxy_module
        response = _load_balancer_503()
        response.status = status
        assert pu._is_load_balancer_503(response) is False

    def test_oversized_or_non_bytes_bodies_fail_closed(self, proxy_module):
        pu, _ = proxy_module
        padded = LOAD_BALANCER_503_PAGE + b" " * (pu._LOAD_BALANCER_503_MAX_BODY_BYTES + 1)
        assert pu._is_load_balancer_503(_load_balancer_503(data=padded)) is False
        assert pu._is_load_balancer_503(_load_balancer_503(data=None)) is False
        assert (
            pu._is_load_balancer_503(_load_balancer_503(data=LOAD_BALANCER_503_PAGE.decode()))
            is False
        )

    def test_bytearray_body_is_accepted(self, proxy_module):
        pu, _ = proxy_module
        response = _load_balancer_503(data=bytearray(LOAD_BALANCER_503_PAGE))
        assert pu._is_load_balancer_503(response) is True


class TestMutatingReplayAfterLoadBalancer503:
    """A mutating request is replayed only after the load balancer's own 503."""

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_load_balancer_503_is_replayed_then_succeeds(self, proxy_module, method):
        pu, _ = proxy_module
        first = _load_balancer_503()
        created = _target_response(201, b'{"id":"job-1"}')
        mock_http = MagicMock()
        mock_http.request.side_effect = [first, created]

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep") as sleep:
            result = pu.forward_request(
                "https://example.com/api/v1/manifests", method, {}, '{"manifests":[]}'
            )

        assert result["statusCode"] == 201
        assert result["body"] == '{"id":"job-1"}'
        assert mock_http.request.call_count == 2
        first.release_conn.assert_called_once()
        sleep.assert_called_once_with(pytest.approx(pu._RETRY_BACKOFF_BASE))
        # The replay is byte-identical to the first attempt: same method,
        # URL, signed headers, and body.
        assert mock_http.request.call_args_list[0].args == mock_http.request.call_args_list[1].args
        assert (
            mock_http.request.call_args_list[0].kwargs["body"]
            == mock_http.request.call_args_list[1].kwargs["body"]
            == b'{"manifests":[]}'
        )

    def test_persistent_load_balancer_503_is_relayed_after_the_attempt_budget(self, proxy_module):
        pu, _ = proxy_module
        responses = [_load_balancer_503() for _ in range(pu._MAX_RETRIES)]
        mock_http = MagicMock()
        mock_http.request.side_effect = responses

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep"):
            result = pu.forward_request("https://example.com/api", "POST", {}, "{}")

        assert result["statusCode"] == 503
        assert result["body"] == LOAD_BALANCER_503_PAGE.decode()
        assert result["headers"]["Server"] == "awselb/2.0"
        assert mock_http.request.call_count == pu._MAX_RETRIES
        for response in responses[:-1]:
            response.release_conn.assert_called_once()
        responses[-1].release_conn.assert_not_called()

    def test_target_503_after_a_load_balancer_503_is_relayed_unreplayed(self, proxy_module):
        """Once a target has answered, the request is not replayed again."""
        pu, _ = proxy_module
        first = _load_balancer_503()
        second = _target_response(503, b'{"detail":"Manifest processor not ready"}')
        mock_http = MagicMock()
        mock_http.request.side_effect = [first, second]

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep"):
            result = pu.forward_request("https://example.com/api", "POST", {}, "{}")

        assert result["statusCode"] == 503
        assert result["body"] == '{"detail":"Manifest processor not ready"}'
        assert result["headers"]["Server"] == "uvicorn"
        assert mock_http.request.call_count == 2
        second.release_conn.assert_not_called()

    @pytest.mark.parametrize(
        ("error", "expected_status", "expected_error"),
        [
            (urllib3.exceptions.TimeoutError("read timed out"), 504, "Gateway timeout"),
            (_refused(), 503, "Service unavailable"),
            (_reset(), 503, "Service unavailable"),
        ],
    )
    def test_transport_failure_after_a_load_balancer_503_is_reported_not_masked(
        self, proxy_module, error, expected_status, expected_error
    ):
        """The replay may have been applied, so the earlier 503 page is not relayed."""
        pu, _ = proxy_module
        first = _load_balancer_503()
        mock_http = MagicMock()
        mock_http.request.side_effect = [first, error]

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep"):
            result = pu.forward_request("https://example.com/api", "POST", {}, "{}")

        assert result["statusCode"] == expected_status
        assert json.loads(result["body"]) == {
            "error": expected_error,
            "message": "Upstream failed after 2 attempt(s)",
        }
        assert mock_http.request.call_count == 2

    def test_transport_failure_on_the_first_attempt_is_not_replayed(self, proxy_module):
        pu, _ = proxy_module
        mock_http = MagicMock()
        mock_http.request.side_effect = urllib3.exceptions.TimeoutError("read timed out")

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep") as sleep:
            result = pu.forward_request("https://example.com/api", "POST", {}, "{}")

        assert result["statusCode"] == 504
        assert json.loads(result["body"])["message"] == "Upstream failed after 1 attempt(s)"
        assert mock_http.request.call_count == 1
        sleep.assert_not_called()

    def test_read_only_requests_keep_replaying_every_retryable_answer(self, proxy_module):
        """GET does not consult the classifier: a target 503 is still retried."""
        pu, _ = proxy_module
        first = _target_response(503, b'{"detail":"not ready"}')
        ok = _target_response(200, b'{"ok":true}')
        mock_http = MagicMock()
        mock_http.request.side_effect = [first, ok]

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep"):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 200
        assert mock_http.request.call_count == 2

    def test_429_retries_then_succeeds(self, proxy_module):
        """429 should retry and succeed if next attempt returns 200."""
        pu, _ = proxy_module

        fail_response = MagicMock()
        fail_response.status = 429

        ok_response = MagicMock()
        ok_response.status = 200
        ok_response.headers = {"Content-Type": "application/json"}
        ok_response.data = b'{"ok": true}'

        mock_http = MagicMock()
        mock_http.request.side_effect = [fail_response, ok_response]

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 200
        assert mock_http.request.call_count == 2

    def test_504_retries(self, proxy_module):
        """504 should be retried."""
        pu, _ = proxy_module

        fail_response = MagicMock()
        fail_response.status = 504

        ok_response = MagicMock()
        ok_response.status = 200
        ok_response.headers = {}
        ok_response.data = b'{"ok": true}'

        mock_http = MagicMock()
        mock_http.request.side_effect = [fail_response, ok_response]

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 200

    def test_non_retryable_status_returned_immediately(self, proxy_module):
        """Non-retryable status codes (400, 404, etc.) should return immediately."""
        pu, _ = proxy_module

        mock_response = MagicMock()
        mock_response.status = 404
        mock_response.headers = {"Content-Type": "application/json"}
        mock_response.data = b'{"error": "Not found"}'

        mock_http = MagicMock()
        mock_http.request.return_value = mock_response

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 404
        assert mock_http.request.call_count == 1


class TestBuildSuccessResponse:
    """Tests for _build_success_response hop-by-hop header removal."""

    def test_removes_hop_by_hop_headers(self, proxy_module):
        """Hop-by-hop headers should be stripped from response."""
        pu, _ = proxy_module

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.headers = {
            "Content-Type": "application/json",
            "Connection": "keep-alive",
            "Keep-Alive": "timeout=5",
            "Transfer-Encoding": "chunked",
            "X-Custom": "preserved",
        }
        mock_response.data = b'{"ok": true}'

        result = pu._build_success_response(mock_response)

        assert result["statusCode"] == 200
        assert "Connection" not in result["headers"]
        assert "connection" not in result["headers"]
        assert "Keep-Alive" not in result["headers"]
        assert "Transfer-Encoding" not in result["headers"]
        assert result["headers"]["X-Custom"] == "preserved"
        assert result["headers"]["Content-Type"] == "application/json"

    def test_removes_lowercase_hop_by_hop(self, proxy_module):
        """Lowercase hop-by-hop headers should also be removed."""
        pu, _ = proxy_module

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.headers = {
            "te": "trailers",
            "trailer": "Expires",
            "upgrade": "websocket",
        }
        mock_response.data = b"{}"

        result = pu._build_success_response(mock_response)

        assert "te" not in result["headers"]
        assert "trailer" not in result["headers"]
        assert "upgrade" not in result["headers"]


class TestForwardRequestBodyEncoding:
    """Tests for body encoding in forward_request."""

    def test_none_body_sends_none(self, proxy_module):
        """None body should send None to urllib3."""
        pu, _ = proxy_module

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.headers = {}
        mock_response.data = b"{}"

        mock_http = MagicMock()
        mock_http.request.return_value = mock_response

        with patch.object(pu, "_http", mock_http):
            pu.forward_request("https://example.com", "GET", {}, None)

        call_kwargs = mock_http.request.call_args[1]
        assert call_kwargs["body"] is None

    def test_string_body_encoded_to_utf8(self, proxy_module):
        """String body should be encoded to UTF-8 bytes."""
        pu, _ = proxy_module

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.headers = {}
        mock_response.data = b"{}"

        mock_http = MagicMock()
        mock_http.request.return_value = mock_response

        with patch.object(pu, "_http", mock_http):
            pu.forward_request("https://example.com", "POST", {}, '{"key": "value"}')

        call_kwargs = mock_http.request.call_args[1]
        assert call_kwargs["body"] == b'{"key": "value"}'

    def test_empty_string_body_sends_none(self, proxy_module):
        """Empty string body should send None (falsy)."""
        pu, _ = proxy_module

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.headers = {}
        mock_response.data = b"{}"

        mock_http = MagicMock()
        mock_http.request.return_value = mock_response

        with patch.object(pu, "_http", mock_http):
            pu.forward_request("https://example.com", "POST", {}, "")

        call_kwargs = mock_http.request.call_args[1]
        assert call_kwargs["body"] is None


class TestGetSecretTokenCaching:
    """Tests for get_secret_token caching behavior."""

    def test_caches_within_ttl(self, proxy_module):
        """Second call within TTL should not hit Secrets Manager."""
        pu, mock_sm = proxy_module

        pu.get_secret_token()
        mock_sm.get_secret_value.reset_mock()

        token = pu.get_secret_token()
        assert token == "test-token"  # nosec B105  # test assertion against fixture value, not a real credential
        mock_sm.get_secret_value.assert_not_called()

    def test_refreshes_after_ttl(self, proxy_module):
        """Call after TTL should refresh from Secrets Manager."""
        pu, mock_sm = proxy_module

        pu.get_secret_token()
        now = time.monotonic()
        pu._cache_timestamp = now - 400
        pu._last_successful_refresh = now - 400
        pu._last_refresh_attempt = 0.0  # Expire normal TTL and permit refresh

        mock_sm.get_secret_value.return_value = {"SecretString": json.dumps({"token": "new-token"})}

        token = pu.get_secret_token()
        assert token == "new-token"  # nosec B105  # test assertion against fixture value, not a real credential

    def test_stale_cache_on_sm_failure(self, proxy_module):
        """SM failure with existing cache should return stale token."""
        pu, mock_sm = proxy_module

        pu.get_secret_token()
        now = time.monotonic()
        pu._cache_timestamp = now - 400
        pu._last_successful_refresh = now - 400
        pu._last_refresh_attempt = 0.0  # Expire normal TTL and permit refresh

        mock_sm.get_secret_value.side_effect = Exception("SM down")

        token = pu.get_secret_token()
        assert token == "test-token"  # Stale cache

    def test_stale_cache_refresh_is_throttled(self, proxy_module):
        """Requests inside the retry window reuse bounded stale data without an SM call."""
        pu, mock_sm = proxy_module
        pu.get_secret_token()
        now = time.monotonic()
        pu._last_successful_refresh = now - pu._CACHE_TTL_SECONDS - 1
        pu._cache_timestamp = pu._last_successful_refresh
        pu._last_refresh_attempt = now
        mock_sm.get_secret_value.reset_mock()

        assert pu.get_secret_token() == "test-token"
        mock_sm.get_secret_value.assert_not_called()

    def test_stale_cache_expires_at_max_age(self, proxy_module):
        """A signing key older than the stale ceiling fails closed on refresh failure."""
        pu, mock_sm = proxy_module
        pu.get_secret_token()
        now = time.monotonic()
        pu._last_successful_refresh = now - pu._CACHE_MAX_STALE_SECONDS - 1
        pu._cache_timestamp = pu._last_successful_refresh
        pu._last_refresh_attempt = 0.0
        mock_sm.get_secret_value.side_effect = Exception("SM down")

        with pytest.raises(RuntimeError, match="Authentication signing key is unavailable"):
            pu.get_secret_token()

    def test_no_cache_and_sm_failure_raises(self, proxy_module):
        """SM failure with no cache should raise RuntimeError."""
        pu, mock_sm = proxy_module

        mock_sm.get_secret_value.side_effect = Exception("SM down")

        with pytest.raises(RuntimeError, match="Authentication signing key is unavailable"):
            pu.get_secret_token()


class TestForwardRequestSuccess:
    """Tests for successful forward_request scenarios."""

    def test_200_with_json_body(self, proxy_module):
        """200 response should be returned with decoded body."""
        pu, _ = proxy_module

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.headers = {"Content-Type": "application/json"}
        mock_response.data = b'{"result": "ok"}'

        mock_http = MagicMock()
        mock_http.request.return_value = mock_response

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request(
                "https://example.com/api",
                "POST",
                {"Accept": "application/json"},
                '{"input": "data"}',
                timeout=10.0,
            )

        assert result["statusCode"] == 200
        assert result["body"] == '{"result": "ok"}'
        assert result["headers"]["Content-Type"] == "application/json"

    def test_201_returned_immediately(self, proxy_module):
        """201 Created should be returned without retry."""
        pu, _ = proxy_module

        mock_response = MagicMock()
        mock_response.status = 201
        mock_response.headers = {}
        mock_response.data = b'{"id": "123"}'

        mock_http = MagicMock()
        mock_http.request.return_value = mock_response

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "POST", {}, '{"name": "test"}')

        assert result["statusCode"] == 201
        assert mock_http.request.call_count == 1

    def test_custom_timeout_passed_to_urllib3(self, proxy_module):
        """Custom timeout should bound urllib3's total attempt time."""
        pu, _ = proxy_module

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.headers = {}
        mock_response.data = b"{}"

        mock_http = MagicMock()
        mock_http.request.return_value = mock_response

        with patch.object(pu, "_http", mock_http):
            pu.forward_request("https://example.com", "GET", {}, None, timeout=5.0)

        request_timeout = mock_http.request.call_args.kwargs["timeout"]
        assert isinstance(request_timeout, urllib3.Timeout)
        assert 0 < request_timeout.total <= 5.0


class _NonceCheckingBackend:
    """The backend's HMAC check (gco/services/auth_middleware.py), in miniature.

    A valid envelope consumes its nonce; a nonce seen before is refused with
    the middleware's 403. ``answers`` are what the service behind the
    middleware returns to successive authenticated requests.
    """

    def __init__(self, key: str, answers: list[MagicMock]) -> None:
        self.key = key
        self.answers = list(answers)
        self.seen_nonces: list[str] = []
        self.replays = 0

    def request(self, method, url, headers, body, timeout):
        parsed = urlsplit(url)
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        canonical = "\n".join(
            [
                "v1",
                headers["x-gco-timestamp"],
                headers["x-gco-nonce"],
                method,
                target,
                hashlib.sha256(body or b"").hexdigest(),
            ]
        )
        expected = hmac.new(self.key.encode(), canonical.encode(), hashlib.sha256).hexdigest()
        assert hmac.compare_digest(expected, headers["x-gco-signature"])
        if headers["x-gco-nonce"] in self.seen_nonces:
            self.replays += 1
            return _target_response(
                403,
                b'{"detail":"Forbidden - requests must come through authenticated API Gateway"}',
            )
        self.seen_nonces.append(headers["x-gco-nonce"])
        return self.answers.pop(0)


class TestReadOnlyRetriesSignAfresh:
    """Each read-only retry carries a new HMAC envelope.

    The backend accepts a nonce once. Re-sending the first attempt's envelope
    turned a retry that reached the same pod into "403 Forbidden - requests
    must come through authenticated API Gateway" instead of the real answer.
    """

    def test_every_retry_carries_the_envelope_resign_headers_returns(self, proxy_module):
        pu, _ = proxy_module
        mock_http = MagicMock()
        mock_http.request.side_effect = [
            _target_response(503, b'{"detail":"not ready"}'),
            _target_response(502, b"bad gateway"),
            _target_response(200, b'{"ok":true}'),
        ]
        fresh = iter(
            [
                {"x-gco-nonce": "n2", "x-gco-signature": "s2"},
                {"x-gco-nonce": "n3", "x-gco-signature": "s3"},
            ]
        )
        resign = MagicMock(side_effect=lambda: next(fresh))

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep"):
            result = pu.forward_request(
                "https://example.com/api",
                "GET",
                {"accept": "application/json", "x-gco-nonce": "n1", "x-gco-signature": "s1"},
                None,
                resign_headers=resign,
            )

        assert result["statusCode"] == 200
        sent = [call.kwargs["headers"] for call in mock_http.request.call_args_list]
        assert [headers["x-gco-nonce"] for headers in sent] == ["n1", "n2", "n3"]
        assert [headers["x-gco-signature"] for headers in sent] == ["s1", "s2", "s3"]
        assert all(headers["accept"] == "application/json" for headers in sent)
        assert resign.call_count == 2

    def test_retry_of_a_503_from_a_nonce_checking_backend_returns_the_real_answer(
        self, proxy_module
    ):
        pu, _ = proxy_module
        target_url = "https://example.com/api/v1/jobs?limit=5"
        backend = _NonceCheckingBackend(
            "signing-key",
            [
                _target_response(503, b'{"detail":"Manifest processor not ready"}'),
                _target_response(200, b'{"jobs":[]}'),
            ],
        )

        def sign():
            return pu.build_signed_headers("signing-key", "GET", target_url, None)

        with patch.object(pu, "_http", backend), patch.object(pu.time, "sleep"):
            result = pu.forward_request(target_url, "GET", sign(), None, resign_headers=sign)

        assert result["statusCode"] == 200
        assert result["body"] == '{"jobs":[]}'
        assert backend.replays == 0
        assert len(set(backend.seen_nonces)) == 2

    def test_mutating_replay_after_the_load_balancer_503_keeps_its_envelope(self, proxy_module):
        """No target saw the first envelope, so the replay stays byte-identical."""
        pu, _ = proxy_module
        mock_http = MagicMock()
        mock_http.request.side_effect = [
            _load_balancer_503(),
            _target_response(201, b'{"id":"job-1"}'),
        ]
        resign = MagicMock()

        with patch.object(pu, "_http", mock_http), patch.object(pu.time, "sleep"):
            result = pu.forward_request(
                "https://example.com/api",
                "POST",
                {"x-gco-nonce": "n1"},
                "{}",
                resign_headers=resign,
            )

        assert result["statusCode"] == 201
        resign.assert_not_called()
        first, second = mock_http.request.call_args_list
        assert first.kwargs["headers"] == second.kwargs["headers"] == {"x-gco-nonce": "n1"}


class TestBoundedEnvParsing:
    """Malformed or out-of-range tuning values fall back to the defaults."""

    def test_float_falls_back_on_garbage_and_out_of_range(self, proxy_module, monkeypatch):
        pu, _ = proxy_module
        monkeypatch.setenv("PROXY_TUNING", "not-a-number")
        assert pu._bounded_env_float("PROXY_TUNING", 0.3, 0.0, 5.0) == 0.3
        monkeypatch.setenv("PROXY_TUNING", "9.5")
        assert pu._bounded_env_float("PROXY_TUNING", 0.3, 0.0, 5.0) == 0.3
        monkeypatch.setenv("PROXY_TUNING", "1.5")
        assert pu._bounded_env_float("PROXY_TUNING", 0.3, 0.0, 5.0) == 1.5

    def test_int_falls_back_on_garbage_and_out_of_range(self, proxy_module, monkeypatch):
        pu, _ = proxy_module
        monkeypatch.setenv("PROXY_TUNING", "three")
        assert pu._bounded_env_int("PROXY_TUNING", 3, 1, 5) == 3
        monkeypatch.setenv("PROXY_TUNING", "0")
        assert pu._bounded_env_int("PROXY_TUNING", 3, 1, 5) == 3
        monkeypatch.setenv("PROXY_TUNING", "4")
        assert pu._bounded_env_int("PROXY_TUNING", 3, 1, 5) == 4


class _LockThatLetsAnotherRefreshWin:
    """Stand-in for ``_secret_lock`` that mutates module state on acquisition.

    Simulates the race the double-checked locking in ``get_secret_token``
    exists for: by the time this caller acquires the lock, a concurrent
    invocation has already finished its own refresh (or refresh attempt).
    """

    def __init__(self, module, on_acquire):
        self._module = module
        self._on_acquire = on_acquire

    def __enter__(self):
        self._on_acquire(self._module)

    def __exit__(self, *exc_info):
        return False


class TestGetSecretTokenDoubleCheckedLocking:
    def test_fresh_refresh_by_another_caller_is_reused_under_the_lock(self, proxy_module):
        pu, mock_sm = proxy_module
        # Expired from this caller's point of view before it takes the lock.
        pu._cached_secret = "old-token"  # nosec B105  # fixture value, not a credential
        pu._last_successful_refresh = time.monotonic() - pu._CACHE_TTL_SECONDS - 1
        pu._last_refresh_attempt = 0.0

        def other_caller_refreshed(module):
            module._cached_secret = "refreshed-elsewhere"  # nosec B105  # fixture value
            module._last_successful_refresh = time.monotonic()

        pu._secret_lock = _LockThatLetsAnotherRefreshWin(pu, other_caller_refreshed)

        assert pu.get_secret_token() == "refreshed-elsewhere"  # nosec B105  # fixture value
        mock_sm.get_secret_value.assert_not_called()

    def test_recent_failed_attempt_by_another_caller_keeps_stale_key(self, proxy_module):
        pu, mock_sm = proxy_module
        pu._cached_secret = "stale-token"  # nosec B105  # fixture value, not a credential
        pu._last_successful_refresh = time.monotonic() - pu._CACHE_TTL_SECONDS - 1
        pu._last_refresh_attempt = 0.0

        def other_caller_just_tried(module):
            module._last_refresh_attempt = time.monotonic()

        pu._secret_lock = _LockThatLetsAnotherRefreshWin(pu, other_caller_just_tried)

        assert pu.get_secret_token() == "stale-token"  # nosec B105  # fixture value
        mock_sm.get_secret_value.assert_not_called()

    def test_empty_token_in_secret_fails_closed(self, proxy_module):
        pu, mock_sm = proxy_module
        mock_sm.get_secret_value.return_value = {"SecretString": json.dumps({"token": ""})}

        with pytest.raises(RuntimeError, match="Authentication signing key is unavailable"):
            pu.get_secret_token()


class TestForwardRequestTlsAndTrust:
    def test_tls_verification_failure_is_a_bounded_502(self, proxy_module):
        pu, _ = proxy_module
        mock_http = MagicMock()
        mock_http.request.side_effect = urllib3.exceptions.SSLError("certificate verify failed")

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 502
        assert json.loads(result["body"]) == {"error": "Backend TLS verification failed"}
        assert mock_http.request.call_count == 1

    def test_unavailable_trust_bundle_is_a_503_before_any_request(self, proxy_module):
        pu, _ = proxy_module

        with (
            patch.object(pu, "_http", None),
            patch.object(pu, "get_backend_http_pool", side_effect=RuntimeError("no bundle")),
        ):
            result = pu.forward_request("https://example.com/api", "GET", {}, None)

        assert result["statusCode"] == 503
        assert json.loads(result["body"]) == {"error": "Backend trust is temporarily unavailable"}


class TestForwardRequestBudgetEdges:
    def test_exhausted_budget_returns_504_without_a_request(self, proxy_module):
        pu, _ = proxy_module
        mock_http = MagicMock()

        with patch.object(pu, "_http", mock_http):
            result = pu.forward_request("https://example.com/api", "GET", {}, None, timeout=0.0)

        assert result["statusCode"] == 504
        assert json.loads(result["body"]) == {"error": "Gateway timeout"}
        mock_http.request.assert_not_called()

    def test_retryable_status_is_relayed_when_backoff_would_overrun(self, proxy_module):
        pu, _ = proxy_module
        response = MagicMock(status=503, headers={}, data=b"busy")
        mock_http = MagicMock()
        mock_http.request.return_value = response

        with (
            patch.object(pu, "_http", mock_http),
            patch.object(pu, "_RETRY_BACKOFF_BASE", 100.0),
        ):
            result = pu.forward_request("https://example.com/api", "GET", {}, None, timeout=1.0)

        # One attempt, then the backoff would outlive the budget, so the last
        # upstream answer is relayed instead of a synthetic timeout.
        assert result["statusCode"] == 503
        assert result["body"] == "busy"
        assert mock_http.request.call_count == 1
        response.release_conn.assert_called_once()

    def test_unparseable_target_port_is_rejected(self, proxy_module):
        pu, _ = proxy_module
        with pytest.raises(ValueError, match="invalid port"):
            pu.forward_request("https://example.com:notaport/api", "GET", {}, None)


class TestBuildTargetUrlValidation:
    def test_unparseable_endpoint_port_is_rejected(self, proxy_module):
        pu, _ = proxy_module
        with pytest.raises(ValueError, match="Invalid proxy endpoint"):
            pu.build_target_url("https://example.com:notaport", "/api", None)

    @pytest.mark.parametrize(
        "endpoint",
        [
            "http://example.com",
            "https://example.com:8443",
            "https://user:pw@example.com",
            "https://example.com/?q=1",
            "https://example.com/#frag",
        ],
    )
    def test_non_https_443_endpoints_are_rejected(self, proxy_module, endpoint):
        pu, _ = proxy_module
        with pytest.raises(ValueError, match="HTTPS on port 443"):
            pu.build_target_url(endpoint, "/api", None)


def _addresses(*ips):
    return lambda host, port, *args, **kwargs: [
        (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
        for ip in ips
    ]


class TestConnectBudgetAcrossAddresses:
    """urllib3 spends the connect timeout on each resolved address in turn.

    Global Accelerator answers with two anycast addresses; in the minutes after
    a Region's load balancer first joins it, both can black-hole the connect.
    An attempt then ran twice its budget, the Lambda hit its own timeout, and
    API Gateway answered "Endpoint request timed out" with nothing logged.
    """

    @pytest.mark.parametrize(
        ("ips", "remaining", "expected"),
        [
            (("198.51.100.1",), 20.0, 5.0),
            (("198.51.100.1", "198.51.100.2"), 20.0, 5.0),
            (("198.51.100.1", "198.51.100.2"), 6.0, 3.0),
            (("10.0.1.5", "10.0.2.5", "10.0.3.5", "10.0.4.5", "10.0.5.5", "10.0.6.5"), 12.0, 2.0),
            (("198.51.100.1", "198.51.100.1", "2001:db8::1"), 9.0, 4.5),
        ],
    )
    def test_the_per_address_limit_keeps_every_address_inside_the_budget(
        self, packaged_proxy_module, monkeypatch, ips, remaining, expected
    ):
        monkeypatch.setattr(socket, "getaddrinfo", _addresses(*ips))
        assert packaged_proxy_module._connect_timeout(
            "https://accelerator.example/api", remaining
        ) == pytest.approx(expected)

    def test_a_failed_lookup_counts_as_one_address(self, packaged_proxy_module, monkeypatch):
        def fail(*_args, **_kwargs):
            raise socket.gaierror("name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", fail)
        assert packaged_proxy_module._connect_timeout("https://x.example/api", 3.0) == 3.0

    def test_the_lookup_uses_urllib3s_address_family_and_port_443(
        self, packaged_proxy_module, monkeypatch
    ):
        seen = []

        def record(host, port, family, socktype, *args, **kwargs):
            seen.append((host, port, family, socktype))
            return []

        monkeypatch.setattr(socket, "getaddrinfo", record)
        packaged_proxy_module._connect_timeout("https://accelerator.example/api", 4.0)
        assert seen == [
            (
                "accelerator.example",
                443,
                urllib3.util.connection.allowed_gai_family(),
                socket.SOCK_STREAM,
            )
        ]

    def test_each_attempt_gets_the_split_connect_limit_and_the_shared_total(
        self, proxy_module, monkeypatch
    ):
        pu, _ = proxy_module
        monkeypatch.setattr(socket, "getaddrinfo", _addresses("198.51.100.1", "198.51.100.2"))
        mock_http = MagicMock()
        mock_http.request.side_effect = urllib3.exceptions.ConnectTimeoutError("timed out")

        with (
            patch.object(pu, "_http", mock_http),
            patch.object(pu.time, "monotonic", side_effect=[0.0, 0.0, 6.0, 6.0, 8.0]),
            patch.object(pu.time, "sleep"),
        ):
            result = pu.forward_request(
                "https://accelerator.example/api", "GET", {}, None, timeout=8.0
            )

        assert result["statusCode"] == 504
        timeouts = [call.kwargs["timeout"] for call in mock_http.request.call_args_list]
        assert [t.total for t in timeouts] == pytest.approx([8.0, 2.0])
        assert [t.connect_timeout for t in timeouts] == pytest.approx([4.0, 1.0])
