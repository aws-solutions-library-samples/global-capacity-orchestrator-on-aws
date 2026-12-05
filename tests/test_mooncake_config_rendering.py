"""Connector chaining and runtime config rendering for mooncake endpoints.

Two pure builders in :mod:`gco.services.inference_monitor` shape how a
disaggregated endpoint talks to the KV fabric:

- :func:`build_kv_transfer_config` turns a ``mooncake`` spec block plus a worker
  role into vLLM's ``--kv-transfer-config`` JSON. For mode ``both`` it composes
  the transfer connector and the store connector into a single ``MultiConnector``
  chain, and it refuses any role a mode does not support.
- :func:`render_mooncake_config` renders the ``mooncake.json`` contents mounted
  into each pod, carrying the RDMA/TCP transport and the optional key-value
  store, and only keys vLLM's ``MooncakeStoreConfig.from_file`` reads.

These examples pin the exact connector chain for mode ``both``, the explicit
EFA/TCP connector transport settings, rejection of an unsupported
``(mode, role)`` pair, the rendered config across the rdma/tcp transports and
the store-on/store-off choice, and that the deprecated ``cold_tier_enabled`` and
``offload`` settings are never rendered.
"""

from __future__ import annotations

import json
import re

import pytest

from gco.services.inference_monitor import (
    build_kv_transfer_config,
    mooncake_config_digest,
    render_mooncake_config,
)


def test_both_mode_chains_transfer_then_store_sharing_kv_role() -> None:
    """Mode ``both`` wraps the transfer and store connectors in order.

    The emitted ``MultiConnector`` carries exactly two ordered sub-connectors —
    ``MooncakeConnector`` first, ``MooncakeStoreConnector`` second — and both
    sub-connectors share the worker role's ``kv_role``.
    """
    rendered = build_kv_transfer_config({"mode": "both"}, "prefill")

    parsed = json.loads(rendered)
    assert parsed["kv_connector"] == "MultiConnector"
    assert parsed["kv_role"] == "kv_producer"

    connectors = parsed["kv_connector_extra_config"]["connectors"]
    assert [c["kv_connector"] for c in connectors] == [
        "MooncakeConnector",
        "MooncakeStoreConnector",
    ]
    assert connectors[0]["kv_role"] == "kv_producer"
    assert connectors[0]["kv_connector_extra_config"] == {
        "mooncake_protocol": "efa",
        "device_name": "",
    }
    assert connectors[1]["kv_role"] == "kv_producer"


def test_both_mode_decode_role_shares_consumer_role_across_chain() -> None:
    """The decode role propagates ``kv_consumer`` to both chained connectors."""
    parsed = json.loads(build_kv_transfer_config({"mode": "both"}, "decode"))

    connectors = parsed["kv_connector_extra_config"]["connectors"]
    assert parsed["kv_role"] == "kv_consumer"
    assert connectors[0]["kv_role"] == "kv_consumer"
    assert connectors[1]["kv_role"] == "kv_consumer"


def test_disaggregated_default_selects_efa_with_device_autodetection() -> None:
    """An omitted transfer block explicitly selects EFA and auto-detection."""
    parsed = json.loads(build_kv_transfer_config({"mode": "disaggregated"}, "prefill"))

    assert parsed["kv_connector_extra_config"] == {
        "mooncake_protocol": "efa",
        "device_name": "",
    }


def test_disaggregated_rdma_intent_explicitly_selects_efa_and_device() -> None:
    """GCO's RDMA intent maps to the EFA protocol at the vLLM boundary."""
    parsed = json.loads(
        build_kv_transfer_config(
            {
                "mode": "disaggregated",
                "transfer": {"protocol": "rdma", "device_name": "eth0"},
            },
            "prefill",
        )
    )

    assert parsed["kv_connector_extra_config"] == {
        "mooncake_protocol": "efa",
        "device_name": "eth0",
    }


def test_disaggregated_tcp_intent_uses_tcp_without_dropping_device() -> None:
    """An explicit TCP fallback and its device are forwarded unchanged."""
    parsed = json.loads(
        build_kv_transfer_config(
            {
                "mode": "disaggregated",
                "transfer": {"protocol": "tcp", "device_name": "eth1"},
            },
            "decode",
        )
    )

    assert parsed["kv_connector_extra_config"] == {
        "mooncake_protocol": "tcp",
        "device_name": "eth1",
    }


@pytest.mark.parametrize(
    ("mode", "role"),
    [
        ("disaggregated", "single"),  # store-only role on a disaggregated mode
        ("store", "prefill"),  # split role on a store-only mode
        ("store", "decode"),
        ("both", "single"),  # single role is not part of a chained mode
        ("unknown", "prefill"),  # unrecognized mode
        ("disaggregated", "worker"),  # unrecognized role
    ],
)
def test_unsupported_mode_role_pair_is_rejected_without_config(mode: str, role: str) -> None:
    """An unsupported ``(mode, role)`` pair raises and emits no configuration."""
    with pytest.raises(ValueError, match=re.escape("Unsupported (mode, role) pair: (")):
        build_kv_transfer_config({"mode": mode}, role)


def _region_services() -> dict[str, str]:
    """Resolved in-region addresses the renderer consumes."""
    return {
        "metadata_server": "http://mooncake-master:8080/metadata",
        "master_server_address": "mooncake-master:50051",
    }


#: The keys vLLM v0.34.0's ``MooncakeStoreConfig.from_file`` reads
#: (``vllm/distributed/mooncake_store.py``); it ignores any other key without a
#: warning, so a rendered key outside this set would configure nothing.
_VLLM_STORE_CONFIG_KEYS = frozenset(
    {
        "metadata_server",
        "master_server_address",
        "protocol",
        "device_name",
        "mode",
        "global_segment_size",
        "local_buffer_size",
        "enable_offload",
        "tenant_id",
        "device_name_per_gpu",
    }
)


def test_rdma_transport_is_rendered_when_protocol_is_rdma() -> None:
    """The rendered config echoes the rdma protocol and its device name."""
    mooncake = {"transfer": {"protocol": "rdma", "device_name": "eth0"}}

    cfg = render_mooncake_config(mooncake, _region_services())

    assert cfg["protocol"] == "rdma"
    assert cfg["device_name"] == "eth0"
    assert cfg["metadata_server"] == "http://mooncake-master:8080/metadata"


def test_tcp_transport_is_rendered_when_protocol_is_tcp() -> None:
    """A tcp transport is rendered verbatim in the runtime config."""
    mooncake = {"transfer": {"protocol": "tcp", "device_name": ""}}

    cfg = render_mooncake_config(mooncake, _region_services())

    assert cfg["protocol"] == "tcp"
    assert cfg["device_name"] == ""


def test_transport_defaults_to_rdma_when_unspecified() -> None:
    """Absent transport settings fall back to the rdma default."""
    cfg = render_mooncake_config({}, _region_services())

    assert cfg["protocol"] == "rdma"
    assert cfg["device_name"] == ""


def test_master_address_present_only_when_store_enabled() -> None:
    """The master address appears exactly when the store is enabled."""
    enabled = render_mooncake_config({"store": {"enabled": True}}, _region_services())
    assert enabled["master_server_address"] == "mooncake-master:50051"

    disabled = render_mooncake_config({"store": {"enabled": False}}, _region_services())
    assert "master_server_address" not in disabled

    absent = render_mooncake_config({}, _region_services())
    assert "master_server_address" not in absent


def test_store_global_segment_size_defaults_nonzero() -> None:
    """An enabled store with no explicit segment size renders a non-zero one.

    The Mooncake store runs embedded in each vLLM pod, and embedded mode
    rejects ``global_segment_size == 0``. So when the spec omits it, the
    rendered config must carry a usable (> 0) default rather than ``"0"``.
    """
    cfg = render_mooncake_config({"store": {"enabled": True}}, _region_services())

    assert cfg["global_segment_size"] == "4294967296"
    assert int(cfg["global_segment_size"]) > 0


def test_store_global_segment_size_honors_explicit_value() -> None:
    """An explicit segment size is rendered verbatim, overriding the default."""
    cfg = render_mooncake_config(
        {"store": {"enabled": True, "global_segment_size": "1073741824"}},
        _region_services(),
    )

    assert cfg["global_segment_size"] == "1073741824"


@pytest.mark.parametrize(
    "deprecated",
    [
        {"cold_tier_enabled": True},
        {"offload": "disk"},
        {"cold_tier_enabled": True, "offload": "cpu", "cold_tier_s3_uri": "s3://elsewhere/kv/"},
    ],
)
def test_deprecated_store_settings_are_not_rendered(deprecated: dict[str, object]) -> None:
    """``cold_tier_enabled`` and ``offload`` leave ``mooncake.json`` unchanged.

    The store vLLM embeds in the role pods has no S3 tier and is set up
    without offload, so neither setting is rendered, and neither is a
    ``cold_tier_s3_uri`` typed into the spec or left in the resolved services.
    """
    plain = render_mooncake_config({"store": {"enabled": True}}, _region_services())
    stale_services = dict(_region_services(), cold_tier_s3_uri="s3://regional/mooncake-kv/ep/")

    cfg = render_mooncake_config({"store": {"enabled": True, **deprecated}}, stale_services)

    assert cfg == plain
    assert "cold_tier_s3_uri" not in cfg


@pytest.mark.parametrize(
    "mooncake",
    [
        {},
        {"store": {"enabled": True}},
        {
            "transfer": {"protocol": "tcp", "device_name": "eth0"},
            "store": {
                "enabled": True,
                "global_segment_size": "1073741824",
                "local_buffer_size": "1073741824",
                "cold_tier_enabled": True,
                "offload": "disk",
            },
        },
    ],
)
def test_rendered_keys_are_keys_vllm_reads(mooncake: dict[str, object]) -> None:
    """Every rendered key is one vLLM's store config loader reads."""
    cfg = render_mooncake_config(mooncake, _region_services())

    assert set(cfg) <= _VLLM_STORE_CONFIG_KEYS


def test_config_digest_is_stable_and_tracks_every_rendered_field() -> None:
    """The digest ignores key order but changes when a rendered field changes."""
    hot = render_mooncake_config({"store": {"enabled": True}}, _region_services())
    reordered = dict(reversed(list(hot.items())))
    resized = render_mooncake_config(
        {"store": {"enabled": True, "local_buffer_size": "1073741824"}}, _region_services()
    )

    assert mooncake_config_digest(hot) == mooncake_config_digest(reordered)
    assert len(mooncake_config_digest(hot)) == 64
    assert mooncake_config_digest(hot) != mooncake_config_digest(resized)
