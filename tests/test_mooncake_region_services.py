"""In-region service resolution for mooncake endpoints.

The monitor wires each endpoint to the shared key-value store using values it
resolves for its own region — never values typed into the endpoint spec.
:meth:`InferenceMonitor._resolve_region_services` is the single place that
resolution happens:

- The shared master's RPC address comes from the monitor's environment
  (``MOONCAKE_MASTER_ADDRESS``) and defaults to the in-region
  ``mooncake-master`` Service; it is required whenever the store is enabled.
- The metadata server defaults to the master host on the metadata port.
- Nothing is resolved for the deprecated cold tier: the Mooncake store vLLM
  embeds in the role pods has no S3 tier, so the regional bucket is never
  looked up, and a bucket URI typed into the spec never reaches the result.

These examples pin own-region resolution, the default to the in-region master
Service when no override is configured, and that a cold-tier request makes no
SSM read and adds no cold-tier URI.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


def _make_monitor(region: str = "us-east-1"):
    """Build an :class:`InferenceMonitor` with every K8s client mocked out."""
    with (
        patch("gco.services.inference_monitor.config.load_incluster_config"),
        patch("gco.services.inference_monitor.client.AppsV1Api") as mock_apps,
        patch("gco.services.inference_monitor.client.CoreV1Api") as mock_core,
        patch("gco.services.inference_monitor.client.NetworkingV1Api") as mock_net,
        patch("gco.services.inference_monitor.client.AutoscalingV2Api"),
    ):
        from gco.services.inference_monitor import InferenceMonitor

        monitor = InferenceMonitor(
            cluster_id="test-cluster",
            region=region,
            store=MagicMock(),
            namespace="gco-inference",
            reconcile_interval=5,
        )
        monitor.apps_v1 = mock_apps.return_value
        monitor.core_v1 = mock_core.return_value
        monitor.networking_v1 = mock_net.return_value
        return monitor


@pytest.fixture
def monitor():
    return _make_monitor()


def test_resolves_own_region_master_and_metadata_server(monitor, monkeypatch):
    """A store endpoint resolves the own-region master and its metadata server.

    With the master address present in the environment, the resolution
    carries the master RPC address and the metadata server derived from it,
    and nothing else.
    """
    monkeypatch.setenv("MOONCAKE_MASTER_ADDRESS", "mooncake-master:50051")
    monkeypatch.delenv("MOONCAKE_METADATA_SERVER", raising=False)

    result = monitor._resolve_region_services({"mode": "store", "store": {"enabled": True}})

    assert result.render_skipped is False
    assert result.store_master_unresolved is False
    assert result.error is None
    assert result.region_services == {
        "metadata_server": "http://mooncake-master:8080/metadata",
        "master_server_address": "mooncake-master:50051",
    }


def test_cold_tier_request_reads_no_bucket_and_adds_no_uri(monitor, monkeypatch):
    """A spec that still asks for the deprecated cold tier resolves no bucket.

    The store has no S3 tier to wire, so no SSM client is created, the
    resolution is the same as without the flag, and a ``cold_tier_s3_uri``
    typed into the store block never reaches the result.
    """
    monkeypatch.setenv("MOONCAKE_MASTER_ADDRESS", "mooncake-master:50051")
    monkeypatch.delenv("MOONCAKE_METADATA_SERVER", raising=False)
    mooncake = {
        "mode": "store",
        "store": {
            "enabled": True,
            "cold_tier_enabled": True,
            "cold_tier_s3_uri": "s3://attacker-bucket/elsewhere/",
        },
    }

    with patch("boto3.client") as factory:
        result = monitor._resolve_region_services(mooncake)

    factory.assert_not_called()
    assert result.error is None
    assert result.region_services == {
        "metadata_server": "http://mooncake-master:8080/metadata",
        "master_server_address": "mooncake-master:50051",
    }


def test_store_without_master_address_defaults_to_in_region_service(monitor, monkeypatch):
    """An enabled store with no master-address override defaults to the Service.

    The shared master is a fixed in-cluster Service the monitor provisions per
    region, so when ``MOONCAKE_MASTER_ADDRESS`` is unset the store resolves to
    ``mooncake-master:50051`` rather than deferring.
    """
    monkeypatch.delenv("MOONCAKE_MASTER_ADDRESS", raising=False)

    mooncake = {"mode": "store", "store": {"enabled": True}}

    result = monitor._resolve_region_services(mooncake)

    assert result.render_skipped is False
    assert result.store_master_unresolved is False
    assert result.region_services is not None
    assert result.region_services["master_server_address"] == "mooncake-master:50051"
    assert result.region_services["metadata_server"] == "http://mooncake-master:8080/metadata"


def test_blank_master_address_defaults_to_in_region_service(monitor, monkeypatch):
    """A whitespace-only override is ignored in favour of the in-region Service."""
    monkeypatch.setenv("MOONCAKE_MASTER_ADDRESS", "   ")

    result = monitor._resolve_region_services({"mode": "store", "store": {"enabled": True}})

    assert result.render_skipped is False
    assert result.store_master_unresolved is False
    assert result.region_services["master_server_address"] == "mooncake-master:50051"


def test_disabled_store_resolves_only_the_metadata_server(monitor, monkeypatch):
    """Without the store there is no master to wire, only the metadata server."""
    monkeypatch.delenv("MOONCAKE_MASTER_ADDRESS", raising=False)
    monkeypatch.delenv("MOONCAKE_METADATA_SERVER", raising=False)

    result = monitor._resolve_region_services({"mode": "disaggregated"})

    assert result.region_services == {
        "metadata_server": "http://mooncake-master:8080/metadata",
    }
