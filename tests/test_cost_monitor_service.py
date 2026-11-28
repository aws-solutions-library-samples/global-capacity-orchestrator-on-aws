"""
The cost-monitor core (`gco/services/cost_monitor.py`) — the OpenCost
allocation client (one lazily built verifying `httpx2` client shared across
threads, the `https://opencost-tls.monitoring.svc.cluster.local:9443` default,
fail-closed while the internal CA is missing, released and rebuilt on close),
row normalization, real pyarrow Parquet serialization, deterministic scheduled
report keys, aligned window math, the CostMonitor orchestrator
(generate/skip/list/status), the startup preload of the Parquet writer, and the
environment factory.

Covers the OpenCost allocation client (a verifying client per call that
trusts a rotated internal CA from the next call,
fail-closed while the internal CA is missing, transport failures, non-200s,
malformed bodies), allocation-row normalization, real Parquet
serialization via pyarrow, deterministic scheduled report keys, aligned
window math, the CostMonitor orchestrator (generate/skip/list/status), the
SSM-backed bucket locator (lazy resolution, TTL refresh, stale-cache
fallback, not-yet-published handling), and the environment factory. S3 and
SSM are mocked; OpenCost is answered by an in-memory ``httpx2.MockTransport``
behind the client's real verifying transport; pyarrow runs for real so the
Parquet contract with the Glue table is exercised, not simulated.
"""

from __future__ import annotations

import contextlib
import logging
import ssl
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import httpx2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import gco.services.cost_monitor as cost_monitor_module
from gco.services import internal_tls, tracing
from gco.services.cost_monitor import (
    ADHOC_PREFIX,
    ALLOCATION_REPORT_FIELDS,
    DEFAULT_OPENCOST_BASE_URL,
    SCHEDULED_PREFIX,
    CostMonitor,
    CostReportBucketLocator,
    CostReportBucketUnavailableError,
    OpenCostClient,
    OpenCostUnavailableError,
    ReportWriteError,
    adhoc_report_key,
    aligned_window,
    allocations_to_rows,
    create_cost_monitor_from_env,
    preload_report_writer,
    rows_to_parquet_bytes,
    scheduled_report_key,
)
from gco.services.internal_tls import InternalTLSError

WINDOW_START = datetime(2026, 7, 26, 9, 0, tzinfo=UTC)
WINDOW_END = datetime(2026, 7, 26, 10, 0, tzinfo=UTC)

# Captured before any test swaps them for spies.
_REAL_SYNC_TRANSPORT = httpx2.HTTPTransport
_REAL_VERIFY_FOR_URL = internal_tls.verify_for_url


def _ca_pem(common_name: str) -> bytes:
    """A throwaway self-signed CA certificate, PEM-encoded."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


def _trusted_common_names(context: ssl.SSLContext) -> list[str]:
    """Common names of the CA certificates ``context`` trusts."""
    return [
        value
        for ca in context.get_ca_certs()
        for rdn in ca["subject"]
        for key, value in rdn
        if key == "commonName"
    ]


class _RecordingMockTransport(httpx2.MockTransport):
    """OpenCost answered in memory, recording whether its client closed it."""

    closed = False

    def close(self) -> None:
        self.closed = True
        super().close()


class _OpenCostWire:
    """OpenCost behind the client's real ``httpx2.Client``, answered in memory.

    The internal-CA lookup returns a stand-in context (recording each URL it
    was asked about), the transport constructor is spied, and the tracing seam
    the client passes its transport through swaps in an in-memory transport
    per client.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.context = ssl.create_default_context()
        self.verified_urls: list[str] = []
        self.transport_kwargs: list[dict[str, Any]] = []
        self.wrapped: list[httpx2.BaseTransport] = []
        self.mock_transports: list[_RecordingMockTransport] = []
        self.requests: list[httpx2.Request] = []
        self.handler: Callable[[httpx2.Request], httpx2.Response] = lambda _request: (
            httpx2.Response(200, json={})
        )
        monkeypatch.setattr(internal_tls, "verify_for_url", self.verify)
        monkeypatch.setattr(httpx2, "HTTPTransport", self._transport)
        monkeypatch.setattr(tracing, "wrap_sync_transport", self._wrap)

    def verify(self, url: str, ca_file: object = None) -> ssl.SSLContext:
        self.verified_urls.append(url)
        return self.context

    def _transport(self, **kwargs: Any) -> httpx2.HTTPTransport:
        self.transport_kwargs.append(kwargs)
        return _REAL_SYNC_TRANSPORT(**kwargs)

    def _wrap(self, transport: httpx2.BaseTransport) -> httpx2.BaseTransport:
        self.wrapped.append(transport)

        def handle(request: httpx2.Request) -> httpx2.Response:
            self.requests.append(request)
            return self.handler(request)

        mock = _RecordingMockTransport(handle)
        self.mock_transports.append(mock)
        return mock

    def respond(self, status_code: int = 200, **kwargs: Any) -> None:
        self.handler = lambda _request: httpx2.Response(status_code, **kwargs)

    def fail(self, error_type: type[httpx2.TransportError], message: str) -> None:
        def raise_error(request: httpx2.Request) -> httpx2.Response:
            raise error_type(message, request=request)

        self.handler = raise_error


@pytest.fixture
def opencost_wire(monkeypatch: pytest.MonkeyPatch) -> _OpenCostWire:
    return _OpenCostWire(monkeypatch)


def _allocation(total: float = 1.5, **overrides) -> dict:
    base = {
        "cpuCoreHours": 2.0,
        "cpuCost": 0.5,
        "ramByteHours": float(4 * 1024**3),
        "ramCost": 0.25,
        "gpuHours": 1.0,
        "gpuCost": 0.6,
        "pvCost": 0.05,
        "networkCost": 0.02,
        "loadBalancerCost": 0.03,
        "sharedCost": 0.0,
        "externalCost": 0.0,
        "totalCost": total,
        "totalEfficiency": 0.8,
    }
    base.update(overrides)
    return base


def _monitor(**kwargs) -> CostMonitor:
    defaults = {
        "region": "us-east-1",
        "cluster": "gco-us-east-1",
        "bucket": "gco-cost-reports-123456789012-us-east-2",
        "opencost": MagicMock(spec=OpenCostClient),
        "s3_client": MagicMock(),
    }
    defaults.update(kwargs)
    return CostMonitor(**defaults)


class TestOpenCostClient:
    def test_healthz_true_on_200(self, opencost_wire):
        client = OpenCostClient("http://opencost:9003")
        opencost_wire.respond(200)
        assert client.is_healthy() is True
        [request] = opencost_wire.requests
        assert request.method == "GET"
        assert str(request.url) == "http://opencost:9003/healthz"

    def test_healthz_false_on_non_200(self, opencost_wire):
        client = OpenCostClient("http://opencost:9003")
        opencost_wire.respond(503)
        assert client.is_healthy() is False

    def test_healthz_false_on_transport_error(self, opencost_wire):
        client = OpenCostClient("http://opencost:9003")
        opencost_wire.fail(httpx2.ConnectError, "no")
        assert client.is_healthy() is False

    def test_healthz_false_and_logged_while_the_internal_ca_is_missing(
        self, opencost_wire, monkeypatch, caplog
    ):
        client = OpenCostClient(DEFAULT_OPENCOST_BASE_URL)
        missing = MagicMock(side_effect=InternalTLSError("GCO internal CA bundle is not readable"))
        monkeypatch.setattr(internal_tls, "verify_for_url", missing)

        with caplog.at_level(logging.WARNING, logger=cost_monitor_module.__name__):
            assert client.is_healthy() is False

        assert "OpenCost TLS trust is unavailable" in caplog.text
        assert opencost_wire.requests == []
        # Nothing was cached: once the bundle is mounted the next call builds
        # the client and reaches OpenCost.
        monkeypatch.setattr(internal_tls, "verify_for_url", opencost_wire.verify)
        opencost_wire.respond(200)
        assert client.is_healthy() is True
        assert opencost_wire.verified_urls == [DEFAULT_OPENCOST_BASE_URL]

    def test_https_default_fails_closed_without_a_ca_bundle(self, monkeypatch, tmp_path):
        """The real trust lookup: no projected CA means no request, not plaintext."""
        monkeypatch.setenv("GCO_INTERNAL_CA_FILE", str(tmp_path / "absent-ca.crt"))
        client = OpenCostClient(DEFAULT_OPENCOST_BASE_URL)
        assert client.is_healthy() is False
        with pytest.raises(OpenCostUnavailableError, match="TLS trust is unavailable"):
            client.get_allocation(WINDOW_START, WINDOW_END)

    def test_every_call_gets_its_own_verified_client(self, opencost_wire):
        client = OpenCostClient("https://opencost-tls.monitoring.svc.cluster.local:9443/", 12.5)
        opencost_wire.respond(200, json={"data": []})

        assert client.is_healthy() is True
        assert client.get_allocation(WINDOW_START, WINDOW_END) == {}

        # Trust is looked up per call, on the transport (a client given
        # transport= ignores its own verify), with no environment influence,
        # and each call's client is closed before the call returns.
        assert opencost_wire.verified_urls == [DEFAULT_OPENCOST_BASE_URL] * 2
        assert (
            opencost_wire.transport_kwargs
            == [{"verify": opencost_wire.context, "trust_env": False}] * 2
        )
        assert all(isinstance(wrapped, _REAL_SYNC_TRANSPORT) for wrapped in opencost_wire.wrapped)
        assert [mock.closed for mock in opencost_wire.mock_transports] == [True, True]
        for request in opencost_wire.requests:
            assert request.extensions["timeout"] == {
                "connect": 12.5,
                "read": 12.5,
                "write": 12.5,
                "pool": 12.5,
            }

    def test_concurrent_calls_share_nothing(self, opencost_wire):
        """The reporter and the API handlers call from worker threads at once."""
        client = OpenCostClient("http://opencost:9003")
        opencost_wire.respond(200)
        start = threading.Barrier(8)
        results: list[bool] = []

        def probe() -> None:
            start.wait()
            results.append(client.is_healthy())

        threads = [threading.Thread(target=probe) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert results == [True] * 8
        assert len(opencost_wire.transport_kwargs) == 8
        assert all(mock.closed for mock in opencost_wire.mock_transports)

    def test_a_rotated_internal_ca_is_trusted_from_the_next_call(
        self, opencost_wire, monkeypatch, tmp_path
    ):
        """The real cached lookup: a swapped bundle reaches the next call, no restart."""
        internal_tls.clear_cache()
        monkeypatch.setattr(internal_tls, "verify_for_url", _REAL_VERIFY_FOR_URL)
        ca_file = tmp_path / "ca.crt"
        ca_file.write_bytes(_ca_pem("GCO internal CA"))
        monkeypatch.setenv("GCO_INTERNAL_CA_FILE", str(ca_file))
        client = OpenCostClient(DEFAULT_OPENCOST_BASE_URL)
        opencost_wire.respond(200)

        try:
            assert client.is_healthy() is True
            assert client.is_healthy() is True
            staged = tmp_path / ".ca.crt.new"
            staged.write_bytes(_ca_pem("GCO internal CA (rotated)"))
            staged.replace(ca_file)
            assert client.is_healthy() is True
        finally:
            internal_tls.clear_cache()

        first, unchanged, rotated = (kwargs["verify"] for kwargs in opencost_wire.transport_kwargs)
        # An unchanged bundle reuses its context; the rotated one is trusted alone.
        assert unchanged is first
        assert rotated is not first
        assert _trusted_common_names(rotated) == ["GCO internal CA (rotated)"]

    def test_get_allocation_merges_allocation_sets(self, opencost_wire):
        client = OpenCostClient("http://opencost:9003/")
        payload = {
            "code": 200,
            "data": [
                {"gco-jobs": _allocation(2.0), "monitoring": _allocation(1.0)},
                {"__idle__": _allocation(0.5)},
                "not-a-dict",
            ],
        }
        opencost_wire.respond(200, json=payload)
        merged = client.get_allocation(WINDOW_START, WINDOW_END)
        assert set(merged) == {"gco-jobs", "monitoring", "__idle__"}
        [request] = opencost_wire.requests
        assert request.url.path == "/allocation/compute"
        params = request.url.params
        assert params["window"] == "2026-07-26T09:00:00Z,2026-07-26T10:00:00Z"
        assert params["aggregate"] == "namespace"
        assert params["accumulate"] == "true"

    def test_get_allocation_raises_on_transport_error(self, opencost_wire):
        client = OpenCostClient("http://opencost:9003")
        opencost_wire.fail(httpx2.ReadTimeout, "slow")
        with pytest.raises(OpenCostUnavailableError, match="request failed"):
            client.get_allocation(WINDOW_START, WINDOW_END)

    def test_get_allocation_raises_on_http_error(self, opencost_wire):
        client = OpenCostClient("http://opencost:9003")
        opencost_wire.respond(500)
        with pytest.raises(OpenCostUnavailableError, match="HTTP 500"):
            client.get_allocation(WINDOW_START, WINDOW_END)

    def test_get_allocation_raises_on_non_json(self, opencost_wire):
        client = OpenCostClient("http://opencost:9003")
        opencost_wire.respond(200, content=b"not json")
        with pytest.raises(OpenCostUnavailableError, match="non-JSON"):
            client.get_allocation(WINDOW_START, WINDOW_END)

    def test_get_allocation_raises_on_missing_data(self, opencost_wire):
        client = OpenCostClient("http://opencost:9003")
        opencost_wire.respond(200, json={"code": 200})
        with pytest.raises(OpenCostUnavailableError, match="omitted data"):
            client.get_allocation(WINDOW_START, WINDOW_END)

    def test_get_allocation_raises_while_the_internal_ca_is_missing(
        self, opencost_wire, monkeypatch
    ):
        client = OpenCostClient(DEFAULT_OPENCOST_BASE_URL)
        missing = MagicMock(side_effect=InternalTLSError("GCO internal CA bundle is not readable"))
        monkeypatch.setattr(internal_tls, "verify_for_url", missing)
        with pytest.raises(OpenCostUnavailableError, match="TLS trust is unavailable"):
            client.get_allocation(WINDOW_START, WINDOW_END)
        assert opencost_wire.requests == []


class TestAllocationsToRows:
    def test_rows_carry_every_report_field(self):
        rows = allocations_to_rows(
            {"gco-jobs": _allocation()},
            cluster="gco-us-east-1",
            window_start=WINDOW_START,
            window_end=WINDOW_END,
        )
        assert len(rows) == 1
        assert set(rows[0]) == set(ALLOCATION_REPORT_FIELDS)
        assert rows[0]["namespace"] == "gco-jobs"
        assert rows[0]["cluster"] == "gco-us-east-1"
        assert rows[0]["ram_gib_hours"] == pytest.approx(4.0)
        assert rows[0]["window_start"] == "2026-07-26T09:00:00+00:00"

    def test_rows_sorted_by_descending_total_cost(self):
        rows = allocations_to_rows(
            {
                "cheap": _allocation(0.1),
                "expensive": _allocation(9.0),
                "middle": _allocation(1.0),
            },
            cluster="c",
            window_start=WINDOW_START,
            window_end=WINDOW_END,
        )
        assert [row["namespace"] for row in rows] == ["expensive", "middle", "cheap"]

    def test_malformed_numerics_coerce_to_zero(self):
        rows = allocations_to_rows(
            {"weird": _allocation(totalCost="not-a-number", cpuCost=None, gpuCost=float("nan"))},
            cluster="c",
            window_start=WINDOW_START,
            window_end=WINDOW_END,
        )
        assert rows[0]["total_cost"] == 0.0
        assert rows[0]["cpu_cost"] == 0.0
        assert rows[0]["gpu_cost"] == 0.0

    def test_infinite_numerics_coerce_to_zero(self):
        """json.loads accepts Infinity/-Infinity; either would poison Athena SUMs."""
        rows = allocations_to_rows(
            {"inf": _allocation(totalCost=float("inf"), cpuCost=float("-inf"), gpuCost="inf")},
            cluster="c",
            window_start=WINDOW_START,
            window_end=WINDOW_END,
        )
        assert rows[0]["total_cost"] == 0.0
        assert rows[0]["cpu_cost"] == 0.0
        assert rows[0]["gpu_cost"] == 0.0


class TestParquetSerialization:
    def test_round_trips_through_real_pyarrow(self):
        import io

        import pyarrow.parquet as pq

        rows = allocations_to_rows(
            {"gco-jobs": _allocation(2.5), "__idle__": _allocation(0.5)},
            cluster="gco-us-east-1",
            window_start=WINDOW_START,
            window_end=WINDOW_END,
        )
        payload = rows_to_parquet_bytes(rows)
        table = pq.read_table(io.BytesIO(payload))
        assert table.num_rows == 2
        assert table.column_names == list(ALLOCATION_REPORT_FIELDS)
        namespaces = table.column("namespace").to_pylist()
        assert namespaces == ["gco-jobs", "__idle__"]
        window_starts = table.column("window_start").to_pylist()
        assert window_starts[0] == WINDOW_START

    def test_empty_rows_still_produce_a_valid_file(self):
        import io

        import pyarrow.parquet as pq

        payload = rows_to_parquet_bytes([])
        table = pq.read_table(io.BytesIO(payload))
        assert table.num_rows == 0
        assert table.column_names == list(ALLOCATION_REPORT_FIELDS)


class TestReportWriterPreload:
    """The service loads pyarrow at startup, not on the first scheduled pass."""

    def test_loads_the_parquet_writer(self):
        import sys

        assert preload_report_writer() is True
        assert "pyarrow.parquet" in sys.modules

    def test_missing_pyarrow_is_logged_not_raised(self, caplog):
        def missing(name):
            raise ImportError(f"No module named {name!r}")

        with (
            patch("gco.services.cost_monitor.importlib.import_module", side_effect=missing),
            caplog.at_level("WARNING", logger="gco.services.cost_monitor"),
        ):
            assert preload_report_writer() is False
        assert "cost reports cannot be written" in caplog.text


class TestReportKeys:
    def test_scheduled_key_is_deterministic_and_partitioned(self):
        key_a = scheduled_report_key("us-east-1", WINDOW_START, WINDOW_END)
        key_b = scheduled_report_key("us-east-1", WINDOW_START, WINDOW_END)
        assert key_a == key_b
        assert key_a == (
            f"{SCHEDULED_PREFIX}/region=us-east-1/date=2026-07-26/"
            "allocation-20260726T090000Z-20260726T100000Z.parquet"
        )

    def test_adhoc_keys_are_unique_and_separately_prefixed(self):
        key_a = adhoc_report_key("us-east-1", WINDOW_START, WINDOW_END)
        key_b = adhoc_report_key("us-east-1", WINDOW_START, WINDOW_END)
        assert key_a != key_b
        assert key_a.startswith(f"{ADHOC_PREFIX}/region=us-east-1/date=")
        assert key_a.endswith(".parquet")

    def test_prefixes_stay_in_lockstep_with_stack_constants(self):
        from gco.stacks.constants import (
            COST_REPORT_ADHOC_PREFIX,
            COST_REPORT_SCHEDULED_PREFIX,
        )

        assert SCHEDULED_PREFIX == COST_REPORT_SCHEDULED_PREFIX
        assert ADHOC_PREFIX == COST_REPORT_ADHOC_PREFIX


class TestAlignedWindow:
    def test_returns_most_recent_completed_hour(self):
        now = datetime(2026, 7, 26, 10, 25, 13, tzinfo=UTC)
        start, end = aligned_window(now, 60)
        assert start == datetime(2026, 7, 26, 9, 0, tzinfo=UTC)
        assert end == datetime(2026, 7, 26, 10, 0, tzinfo=UTC)

    def test_exact_boundary_returns_previous_window(self):
        now = datetime(2026, 7, 26, 10, 0, tzinfo=UTC)
        start, end = aligned_window(now, 60)
        assert start == datetime(2026, 7, 26, 9, 0, tzinfo=UTC)
        assert end == datetime(2026, 7, 26, 10, 0, tzinfo=UTC)

    def test_sub_hour_intervals_align(self):
        now = datetime(2026, 7, 26, 10, 25, tzinfo=UTC)
        start, end = aligned_window(now, 15)
        assert start == datetime(2026, 7, 26, 10, 0, tzinfo=UTC)
        assert end == datetime(2026, 7, 26, 10, 15, tzinfo=UTC)


class TestCostMonitorGenerateReport:
    def test_writes_parquet_to_scheduled_key(self):
        monitor = _monitor()
        monitor.opencost.get_allocation.return_value = {"gco-jobs": _allocation(2.0)}

        result = monitor.generate_report(WINDOW_START, WINDOW_END, adhoc=False)

        put_call = monitor._s3.put_object.call_args
        assert put_call.kwargs["Bucket"] == monitor.bucket
        assert put_call.kwargs["Key"] == scheduled_report_key("us-east-1", WINDOW_START, WINDOW_END)
        assert result.row_count == 1
        assert result.total_cost == pytest.approx(2.0)
        assert result.rows == []

    def test_adhoc_report_lands_under_adhoc_prefix_with_rows(self):
        monitor = _monitor()
        monitor.opencost.get_allocation.return_value = {"gco-jobs": _allocation(2.0)}

        result = monitor.generate_report(WINDOW_START, WINDOW_END, adhoc=True, include_rows=True)

        assert monitor._s3.put_object.call_args.kwargs["Key"].startswith(f"{ADHOC_PREFIX}/")
        assert len(result.rows) == 1
        assert result.summary()["row_count"] == 1
        assert "rows" not in result.summary()

    def test_rejects_inverted_and_extreme_windows(self):
        monitor = _monitor()
        with pytest.raises(ValueError, match="after"):
            monitor.generate_report(WINDOW_END, WINDOW_START, adhoc=True)
        with pytest.raises(ValueError, match="capped"):
            monitor.generate_report(WINDOW_START - timedelta(days=10), WINDOW_END, adhoc=True)
        with pytest.raises(ValueError, match="at least"):
            monitor.generate_report(WINDOW_START, WINDOW_START + timedelta(minutes=1), adhoc=True)

    def test_s3_failure_raises_report_write_error(self):
        monitor = _monitor()
        monitor.opencost.get_allocation.return_value = {"gco-jobs": _allocation()}
        monitor._s3.put_object.side_effect = RuntimeError("denied")
        with pytest.raises(ReportWriteError, match="Failed to write"):
            monitor.generate_report(WINDOW_START, WINDOW_END, adhoc=False)

    def test_opencost_failure_propagates(self):
        monitor = _monitor()
        monitor.opencost.get_allocation.side_effect = OpenCostUnavailableError("down")
        with pytest.raises(OpenCostUnavailableError):
            monitor.generate_report(WINDOW_START, WINDOW_END, adhoc=False)


class TestCostMonitorScheduledPass:
    def test_writes_when_window_object_absent(self):
        monitor = _monitor()
        monitor._s3.head_object.side_effect = RuntimeError("404")
        monitor.opencost.get_allocation.return_value = {"gco-jobs": _allocation(3.0)}

        result = monitor.run_scheduled_once(now=datetime(2026, 7, 26, 10, 30, tzinfo=UTC))

        assert result is not None
        assert monitor.last_scheduled_report == result.summary()
        assert monitor.last_error is None

    def test_skips_when_window_object_already_exists(self):
        monitor = _monitor()
        monitor._s3.head_object.return_value = {"ContentLength": 10}

        result = monitor.run_scheduled_once(now=datetime(2026, 7, 26, 10, 30, tzinfo=UTC))

        assert result is None
        monitor._s3.put_object.assert_not_called()

    def test_failure_records_last_error_and_reraises(self):
        monitor = _monitor()
        monitor._s3.head_object.side_effect = RuntimeError("404")
        monitor.opencost.get_allocation.side_effect = OpenCostUnavailableError("down")

        with pytest.raises(OpenCostUnavailableError):
            monitor.run_scheduled_once(now=datetime(2026, 7, 26, 10, 30, tzinfo=UTC))
        assert monitor.last_error == "down"

    def test_interval_is_bounded(self):
        assert _monitor(report_interval_minutes=1).report_interval_minutes == 5
        assert _monitor(report_interval_minutes=100_000).report_interval_minutes == 1_440


class _FakeReportBucket:
    """S3 HEAD/PUT over an in-memory set of keys."""

    def __init__(self) -> None:
        self.keys: list[str] = []
        self.heads = 0

    def head_object(self, Bucket: str, Key: str) -> dict:
        self.heads += 1
        if Key not in self.keys:
            raise RuntimeError("404 Not Found")
        return {"ContentLength": 4}

    def put_object(self, Bucket: str, Key: str, Body: bytes) -> dict:
        self.keys.append(Key)
        return {}


def _window_names(keys: list[str]) -> list[str]:
    return [key.rsplit("allocation-", 1)[1].removesuffix(".parquet") for key in keys]


class TestScheduledBackfill:
    """Windows missed while the pod or OpenCost was down are written later."""

    def test_a_window_missed_during_an_outage_is_written_after_it(self):
        bucket = _FakeReportBucket()
        monitor = _monitor(s3_client=bucket)
        up = {"value": False}

        def allocation(start, end, aggregate="namespace"):
            if not up["value"]:
                raise OpenCostUnavailableError("OpenCost request failed: ConnectError")
            return {"team-a": _allocation(1.0)}

        monitor.opencost.get_allocation.side_effect = allocation
        start = datetime(2026, 11, 17, 10, 0, 30, tzinfo=UTC)
        with patch.object(cost_monitor_module, "rows_to_parquet_bytes", return_value=b"PAR1"):
            for minute in range(120):  # OpenCost is down from 10:00 to 11:05
                now = start + timedelta(minutes=minute)
                up["value"] = now >= datetime(2026, 11, 17, 11, 5, tzinfo=UTC)
                with contextlib.suppress(OpenCostUnavailableError):
                    monitor.run_scheduled_once(now)

        assert "20261117T090000Z-20261117T100000Z" in _window_names(bucket.keys)
        assert "20261117T100000Z-20261117T110000Z" in _window_names(bucket.keys)
        assert len(bucket.keys) == len(set(bucket.keys))
        assert monitor.last_error is None

    def test_backfill_is_bounded_newest_first_and_capped_per_pass(self):
        bucket = _FakeReportBucket()
        monitor = _monitor(s3_client=bucket)
        monitor.opencost.get_allocation.return_value = {"team-a": _allocation(1.0)}
        now = datetime(2026, 7, 26, 10, 30, tzinfo=UTC)

        with patch.object(cost_monitor_module, "rows_to_parquet_bytes", return_value=b"PAR1"):
            newest = monitor.run_scheduled_once(now)
            first_pass = list(bucket.keys)
            for _ in range(20):
                monitor.run_scheduled_once(now)

        assert newest is not None and newest.window_end == "2026-07-26T10:00:00+00:00"
        assert len(first_pass) == cost_monitor_module.MAX_SCHEDULED_REPORTS_PER_PASS
        assert _window_names(first_pass)[:2] == [
            "20260726T090000Z-20260726T100000Z",
            "20260726T080000Z-20260726T090000Z",
        ]
        assert monitor.last_scheduled_report == newest.summary()
        # Everything within the horizon, nothing older.
        assert len(bucket.keys) == cost_monitor_module.SCHEDULED_BACKFILL_HOURS
        assert _window_names(bucket.keys)[-1] == "20260725T100000Z-20260725T110000Z"

    def test_settled_windows_are_not_checked_again(self):
        bucket = _FakeReportBucket()
        monitor = _monitor(s3_client=bucket)
        monitor.opencost.get_allocation.return_value = {"team-a": _allocation(1.0)}
        now = datetime(2026, 7, 26, 10, 30, tzinfo=UTC)
        with patch.object(cost_monitor_module, "rows_to_parquet_bytes", return_value=b"PAR1"):
            for _ in range(10):
                monitor.run_scheduled_once(now)
            heads = bucket.heads
            assert monitor.run_scheduled_once(now) is None

        assert bucket.heads == heads
        # One new window an interval later: one more HEAD, and the memo stays
        # within the horizon.
        with patch.object(cost_monitor_module, "rows_to_parquet_bytes", return_value=b"PAR1"):
            monitor.run_scheduled_once(now + timedelta(hours=1))
        assert bucket.heads == heads + 1
        assert len(monitor._settled_keys) == cost_monitor_module.SCHEDULED_BACKFILL_HOURS

    def test_an_empty_missed_window_is_not_backfilled_but_the_latest_is_written(self):
        bucket = _FakeReportBucket()
        monitor = _monitor(s3_client=bucket)
        monitor.opencost.get_allocation.return_value = {}  # e.g. before the cluster existed
        now = datetime(2026, 7, 26, 10, 30, tzinfo=UTC)

        with patch.object(cost_monitor_module, "rows_to_parquet_bytes", return_value=b"PAR1"):
            result = monitor.run_scheduled_once(now)
            monitor.run_scheduled_once(now)

        assert result is not None and result.row_count == 0
        assert _window_names(bucket.keys) == ["20260726T090000Z-20260726T100000Z"]
        calls = monitor.opencost.get_allocation.call_count
        assert calls == cost_monitor_module.SCHEDULED_BACKFILL_HOURS


class TestCostMonitorListReports:
    def test_lists_newest_first_with_bounded_limit(self):
        monitor = _monitor()
        paginator = MagicMock()
        monitor._s3.get_paginator.return_value = paginator
        paginator.paginate.return_value = [
            {
                "Contents": [
                    {
                        "Key": "reports/region=us-east-1/date=2026-07-25/old.parquet",
                        "Size": 100,
                        "LastModified": datetime(2026, 7, 25, tzinfo=UTC),
                    },
                    {
                        "Key": "reports/region=us-east-1/date=2026-07-26/new.parquet",
                        "Size": 200,
                        "LastModified": datetime(2026, 7, 26, tzinfo=UTC),
                    },
                ]
            }
        ]

        reports = monitor.list_reports(limit=1)

        assert len(reports) == 1
        assert reports[0]["key"].endswith("new.parquet")
        prefix = paginator.paginate.call_args.kwargs["Prefix"]
        assert prefix == f"{SCHEDULED_PREFIX}/region=us-east-1/"

    def test_adhoc_listing_uses_adhoc_prefix(self):
        monitor = _monitor()
        paginator = MagicMock()
        monitor._s3.get_paginator.return_value = paginator
        paginator.paginate.return_value = [{}]

        assert monitor.list_reports(adhoc=True) == []
        prefix = paginator.paginate.call_args.kwargs["Prefix"]
        assert prefix == f"{ADHOC_PREFIX}/region=us-east-1/"


class _FakeListPaginator:
    """list_objects_v2 over a key set: Prefix, Delimiter, and MaxItems as S3 applies them."""

    def __init__(self, keys: list[str]) -> None:
        self.keys = sorted(keys)
        self.calls: list[dict[str, Any]] = []

    def paginate(self, *, Bucket: str, Prefix: str, Delimiter: str | None = None, **kwargs):
        self.calls.append({"Prefix": Prefix, "Delimiter": Delimiter, **kwargs})
        under = [key for key in self.keys if key.startswith(Prefix)]
        if Delimiter:
            prefixes = sorted(
                {
                    Prefix + key[len(Prefix) :].split(Delimiter)[0] + Delimiter
                    for key in under
                    if Delimiter in key[len(Prefix) :]
                }
            )
            contents = [key for key in under if Delimiter not in key[len(Prefix) :]]
            return [
                {
                    "CommonPrefixes": [{"Prefix": p} for p in prefixes],
                    "Contents": self._entries(contents),
                }
            ]
        max_items = kwargs.get("PaginationConfig", {}).get("MaxItems", len(under))
        return [{"Contents": self._entries(under[:max_items])}]

    @staticmethod
    def _entries(keys: list[str]) -> list[dict[str, Any]]:
        entries = []
        for key in keys:
            day = key.split("date=")[1][:10]
            entries.append(
                {
                    "Key": key,
                    "Size": 1,
                    "LastModified": datetime.fromisoformat(day).replace(tzinfo=UTC),
                }
            )
        return entries


class TestBoundedReportListing:
    def test_a_short_listing_reads_only_the_newest_days(self):
        days = [datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=offset) for offset in range(400)]
        keys = [
            f"{SCHEDULED_PREFIX}/region=us-east-1/date={day:%Y-%m-%d}/allocation-{hour:02d}.parquet"
            for day in days
            for hour in range(3)
        ]
        paginator = _FakeListPaginator(keys)
        monitor = _monitor()
        monitor._s3.get_paginator.return_value = paginator

        reports = monitor.list_reports(limit=5)

        assert [report["key"].split("date=")[1][:10] for report in reports] == [
            "2026-02-04",
            "2026-02-04",
            "2026-02-04",
            "2026-02-03",
            "2026-02-03",
        ]
        # One delimiter listing plus the two newest days, not 400 days of objects.
        assert [call["Prefix"].rsplit("/", 2)[-2] for call in paginator.calls[1:]] == [
            "date=2026-02-04",
            "date=2026-02-03",
        ]
        assert paginator.calls[0]["Delimiter"] == "/"

    def test_a_single_day_is_read_up_to_a_cap(self):
        keys = [
            f"{SCHEDULED_PREFIX}/region=us-east-1/date=2026-07-26/allocation-{index:05d}.parquet"
            for index in range(cost_monitor_module._LIST_PARTITION_MAX_OBJECTS + 10)
        ]
        paginator = _FakeListPaginator(keys)
        monitor = _monitor()
        monitor._s3.get_paginator.return_value = paginator

        assert len(monitor.list_reports(limit=1_000)) == 1_000
        assert paginator.calls[1]["PaginationConfig"] == {
            "MaxItems": cost_monitor_module._LIST_PARTITION_MAX_OBJECTS
        }


class TestCostMonitorStatus:
    def test_healthy_with_data(self):
        monitor = _monitor()
        monitor.opencost.is_healthy.return_value = True
        monitor.opencost.get_allocation.return_value = {"gco-jobs": _allocation()}

        status = monitor.status()

        assert status["opencost_healthy"] is True
        assert status["opencost_returning_data"] is True
        assert status["allocation_names"] == ["gco-jobs"]
        assert status["region"] == "us-east-1"

    def test_healthy_but_empty_reports_no_data(self):
        monitor = _monitor()
        monitor.opencost.is_healthy.return_value = True
        monitor.opencost.get_allocation.return_value = {}

        status = monitor.status()

        assert status["opencost_healthy"] is True
        assert status["opencost_returning_data"] is False

    def test_probe_failure_reports_no_data(self):
        monitor = _monitor()
        monitor.opencost.is_healthy.return_value = True
        monitor.opencost.get_allocation.side_effect = OpenCostUnavailableError("boom")

        status = monitor.status()

        assert status["opencost_returning_data"] is False

    def test_unhealthy_skips_the_allocation_probe(self):
        monitor = _monitor()
        monitor.opencost.is_healthy.return_value = False

        status = monitor.status()

        assert status["opencost_healthy"] is False
        monitor.opencost.get_allocation.assert_not_called()


PARAMETER_NAME = "/gco/cost-report-bucket/name"
PUBLISHED_BUCKET = "gco-monitoring-costreportbucketea8cce7a-1a2b3c4d5e6f"


def _ssm_returning(value: str | None) -> MagicMock:
    ssm = MagicMock()
    ssm.get_parameter.return_value = (
        {"Parameter": {"Name": PARAMETER_NAME, "Value": value}} if value is not None else {}
    )
    return ssm


class TestCostReportBucketLocator:
    def test_rejects_empty_identity(self):
        with pytest.raises(ValueError, match="parameter_name"):
            CostReportBucketLocator(" ", "us-east-2", ssm_client=MagicMock())
        with pytest.raises(ValueError, match="region"):
            CostReportBucketLocator(PARAMETER_NAME, "", ssm_client=MagicMock())

    def test_builds_a_regional_ssm_client_by_default(self):
        with patch("gco.services.cost_monitor.boto3.client") as client:
            locator = CostReportBucketLocator(PARAMETER_NAME, "us-east-2")
        assert client.call_args.args == ("ssm",)
        assert client.call_args.kwargs["region_name"] == "us-east-2"
        assert locator.cached is None

    def test_resolves_lazily_and_caches_within_the_refresh_window(self):
        clock = MagicMock(side_effect=[100.0, 200.0])
        ssm = _ssm_returning(PUBLISHED_BUCKET)
        locator = CostReportBucketLocator(
            PARAMETER_NAME, "us-east-2", ssm_client=ssm, refresh_seconds=900, clock=clock
        )
        assert locator.cached is None
        assert locator.resolve() == PUBLISHED_BUCKET
        assert locator.resolve() == PUBLISHED_BUCKET
        ssm.get_parameter.assert_called_once_with(Name=PARAMETER_NAME)
        assert locator.cached == PUBLISHED_BUCKET

    def test_refreshes_once_the_cache_is_stale(self):
        clock = MagicMock(side_effect=[100.0, 1_100.0])
        ssm = _ssm_returning(PUBLISHED_BUCKET)
        locator = CostReportBucketLocator(
            PARAMETER_NAME, "us-east-2", ssm_client=ssm, refresh_seconds=900, clock=clock
        )
        locator.resolve()
        ssm.get_parameter.return_value = {"Parameter": {"Value": "replacement-bucket"}}
        assert locator.resolve() == "replacement-bucket"
        assert ssm.get_parameter.call_count == 2

    def test_unpublished_parameter_is_reported_as_unavailable(self):
        ssm = MagicMock()
        ssm.get_parameter.side_effect = RuntimeError("ParameterNotFound")
        locator = CostReportBucketLocator(PARAMETER_NAME, "us-east-2", ssm_client=ssm)
        with pytest.raises(CostReportBucketUnavailableError, match="not readable yet"):
            locator.resolve()
        assert locator.cached is None

    def test_failed_refresh_keeps_serving_the_last_known_name(self):
        clock = MagicMock(side_effect=[0.0, 5_000.0, 5_001.0])
        ssm = _ssm_returning(PUBLISHED_BUCKET)
        locator = CostReportBucketLocator(
            PARAMETER_NAME, "us-east-2", ssm_client=ssm, refresh_seconds=900, clock=clock
        )
        assert locator.resolve() == PUBLISHED_BUCKET
        ssm.get_parameter.side_effect = RuntimeError("throttled")
        assert locator.resolve() == PUBLISHED_BUCKET
        # The failed refresh re-arms the window: the next call is served from cache.
        assert locator.resolve() == PUBLISHED_BUCKET
        assert ssm.get_parameter.call_count == 2

    @pytest.mark.parametrize(
        "payload", [{}, {"Parameter": {}}, {"Parameter": {"Value": "  "}}, None]
    )
    def test_empty_values_are_unavailable(self, payload):
        ssm = MagicMock()
        ssm.get_parameter.return_value = payload
        locator = CostReportBucketLocator(PARAMETER_NAME, "us-east-2", ssm_client=ssm)
        with pytest.raises(CostReportBucketUnavailableError, match="is empty"):
            locator.resolve()

    def test_zero_refresh_window_reads_every_time(self):
        clock = MagicMock(side_effect=[1.0, 1.0, 1.0])
        ssm = _ssm_returning(PUBLISHED_BUCKET)
        locator = CostReportBucketLocator(
            PARAMETER_NAME, "us-east-2", ssm_client=ssm, refresh_seconds=-5, clock=clock
        )
        assert locator.refresh_seconds == 0.0
        locator.resolve()
        locator.resolve()
        assert ssm.get_parameter.call_count == 2


class TestCostMonitorBucketDiscovery:
    def _discovering_monitor(self, ssm: MagicMock) -> CostMonitor:
        return CostMonitor(
            region="us-east-1",
            cluster="gco-us-east-1",
            bucket_locator=CostReportBucketLocator(PARAMETER_NAME, "us-east-2", ssm_client=ssm),
            opencost=MagicMock(spec=OpenCostClient),
            s3_client=MagicMock(),
        )

    def test_requires_exactly_one_bucket_source(self):
        with pytest.raises(ValueError, match="exactly one"):
            CostMonitor(
                region="us-east-1",
                cluster="c",
                opencost=MagicMock(spec=OpenCostClient),
                s3_client=MagicMock(),
            )
        with pytest.raises(ValueError, match="exactly one"):
            CostMonitor(
                region="us-east-1",
                cluster="c",
                bucket="fixed",
                bucket_locator=CostReportBucketLocator("/p", "us-east-2", ssm_client=MagicMock()),
                opencost=MagicMock(spec=OpenCostClient),
                s3_client=MagicMock(),
            )

    def test_fixed_bucket_reports_its_source(self):
        monitor = _monitor()
        assert monitor.bucket_source == "environment"
        assert monitor.bucket_parameter is None
        assert monitor.status()["bucket_source"] == "environment"

    def test_scheduled_pass_waits_for_publication_without_touching_opencost(self):
        ssm = MagicMock()
        ssm.get_parameter.side_effect = RuntimeError("ParameterNotFound")
        monitor = self._discovering_monitor(ssm)
        assert monitor.bucket is None
        assert monitor.bucket_source == "ssm"
        assert monitor.bucket_parameter == PARAMETER_NAME
        assert monitor.run_scheduled_once(datetime(2026, 7, 26, 10, 25, tzinfo=UTC)) is None
        assert "not readable yet" in str(monitor.last_error)
        monitor.opencost.get_allocation.assert_not_called()
        monitor._s3.head_object.assert_not_called()
        status = monitor.status()
        assert status["bucket"] is None
        assert status["bucket_parameter"] == PARAMETER_NAME

    def test_scheduled_pass_writes_once_the_bucket_is_published(self):
        monitor = self._discovering_monitor(_ssm_returning(PUBLISHED_BUCKET))
        monitor._s3.head_object.side_effect = RuntimeError("404")
        monitor.opencost.get_allocation.return_value = {"gco-jobs": _allocation(2.0)}
        result = monitor.run_scheduled_once(datetime(2026, 7, 26, 10, 25, tzinfo=UTC))
        assert result is not None
        assert monitor._s3.put_object.call_args.kwargs["Bucket"] == PUBLISHED_BUCKET
        assert monitor.bucket == PUBLISHED_BUCKET
        assert monitor.last_error is None

    def test_generate_report_fails_fast_while_unpublished(self):
        ssm = MagicMock()
        ssm.get_parameter.side_effect = RuntimeError("ParameterNotFound")
        monitor = self._discovering_monitor(ssm)
        with pytest.raises(CostReportBucketUnavailableError):
            monitor.generate_report(WINDOW_START, WINDOW_END, adhoc=True)
        monitor.opencost.get_allocation.assert_not_called()

    def test_list_reports_resolves_the_published_bucket(self):
        monitor = self._discovering_monitor(_ssm_returning(PUBLISHED_BUCKET))
        paginator = monitor._s3.get_paginator.return_value
        paginator.paginate.return_value = [{"Contents": []}]
        assert monitor.list_reports() == []
        assert paginator.paginate.call_args.kwargs["Bucket"] == PUBLISHED_BUCKET


class TestCreateFromEnv:
    def test_builds_from_environment(self, monkeypatch):
        monkeypatch.setenv("COST_REPORT_BUCKET", "bucket-x")
        monkeypatch.setenv("REGION", "us-west-2")
        monkeypatch.setenv("CLUSTER_NAME", "gco-us-west-2")
        monkeypatch.setenv("OPENCOST_BASE_URL", "http://opencost.monitoring.svc:9003")
        monkeypatch.setenv("COST_REPORT_INTERVAL_MINUTES", "30")
        with patch("gco.services.cost_monitor.boto3.client"):
            monitor = create_cost_monitor_from_env()
        assert monitor.bucket == "bucket-x"
        assert monitor.bucket_source == "environment"
        assert monitor.region == "us-west-2"
        assert monitor.cluster == "gco-us-west-2"
        assert monitor.report_interval_minutes == 30
        assert monitor.opencost.base_url == "http://opencost.monitoring.svc:9003"

    def test_opencost_defaults_to_the_verified_tls_service(self, monkeypatch, tmp_path):
        monkeypatch.setenv("COST_REPORT_BUCKET", "bucket-x")
        monkeypatch.setenv("REGION", "us-west-2")
        monkeypatch.delenv("OPENCOST_BASE_URL", raising=False)
        monkeypatch.setenv("GCO_INTERNAL_CA_FILE", str(tmp_path / "absent-ca.crt"))
        with patch("gco.services.cost_monitor.boto3.client"):
            monitor = create_cost_monitor_from_env()
        assert monitor.opencost.base_url == (
            "https://opencost-tls.monitoring.svc.cluster.local:9443"
        )
        # Construction read no CA bundle (none exists here, and it did not
        # fail): trust is resolved on each OpenCost call.
        assert monitor.opencost.is_healthy() is False

    def test_discovers_the_bucket_from_the_published_parameter(self, monkeypatch):
        monkeypatch.delenv("COST_REPORT_BUCKET", raising=False)
        monkeypatch.setenv("COST_REPORT_BUCKET_PARAMETER", PARAMETER_NAME)
        monkeypatch.setenv("COST_REPORT_BUCKET_PARAMETER_REGION", "us-east-2")
        monkeypatch.setenv("REGION", "us-west-2")
        with patch("gco.services.cost_monitor.boto3.client") as client:
            monitor = create_cost_monitor_from_env()
        # Construction never touches AWS: the parameter is read lazily.
        assert monitor.bucket is None
        assert monitor.bucket_source == "ssm"
        assert monitor.bucket_parameter == PARAMETER_NAME
        ssm_calls = [call for call in client.call_args_list if call.args == ("ssm",)]
        assert ssm_calls and ssm_calls[0].kwargs["region_name"] == "us-east-2"
        client.return_value.get_parameter.assert_not_called()

    def test_parameter_region_defaults_to_the_service_region(self, monkeypatch):
        monkeypatch.delenv("COST_REPORT_BUCKET", raising=False)
        monkeypatch.delenv("COST_REPORT_BUCKET_PARAMETER_REGION", raising=False)
        monkeypatch.setenv("COST_REPORT_BUCKET_PARAMETER", PARAMETER_NAME)
        monkeypatch.setenv("REGION", "us-west-2")
        with patch("gco.services.cost_monitor.boto3.client") as client:
            create_cost_monitor_from_env()
        ssm_calls = [call for call in client.call_args_list if call.args == ("ssm",)]
        assert ssm_calls[0].kwargs["region_name"] == "us-west-2"

    def test_explicit_bucket_overrides_discovery(self, monkeypatch):
        monkeypatch.setenv("COST_REPORT_BUCKET", "bucket-x")
        monkeypatch.setenv("COST_REPORT_BUCKET_PARAMETER", PARAMETER_NAME)
        monkeypatch.setenv("REGION", "us-west-2")
        with patch("gco.services.cost_monitor.boto3.client"):
            monitor = create_cost_monitor_from_env()
        assert monitor.bucket == "bucket-x"
        assert monitor.bucket_parameter is None

    def test_requires_a_bucket_source_and_region(self, monkeypatch):
        monkeypatch.setenv("REGION", "us-west-2")
        monkeypatch.delenv("COST_REPORT_BUCKET", raising=False)
        monkeypatch.delenv("COST_REPORT_BUCKET_PARAMETER", raising=False)
        with pytest.raises(
            RuntimeError, match="COST_REPORT_BUCKET or COST_REPORT_BUCKET_PARAMETER"
        ):
            create_cost_monitor_from_env()
        monkeypatch.setenv("COST_REPORT_BUCKET", "bucket-x")
        monkeypatch.delenv("REGION", raising=False)
        monkeypatch.delenv("AWS_REGION", raising=False)
        with pytest.raises(RuntimeError, match="REGION"):
            create_cost_monitor_from_env()

    def test_invalid_interval_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("COST_REPORT_BUCKET", "bucket-x")
        monkeypatch.setenv("REGION", "us-west-2")
        monkeypatch.setenv("COST_REPORT_INTERVAL_MINUTES", "not-a-number")
        with patch("gco.services.cost_monitor.boto3.client"):
            monitor = create_cost_monitor_from_env()
        assert monitor.report_interval_minutes == 60
