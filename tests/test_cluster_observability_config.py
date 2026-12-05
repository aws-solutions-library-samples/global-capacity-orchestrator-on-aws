"""Tests for the in-cluster observability configuration in ConfigLoader.
`ConfigLoader.get_cluster_observability_config` defaults/merge and
`_validate_cluster_observability_config`
(enabled/persistence/retention/rotation-schedule validation, every
`persistence_size` a positive Kubernetes quantity, and the `mlflow` sub-block:
an object of known keys, its flag read as written), the retired
`grafana.admin_user` (a warning, passed through unread, absent from the
defaults), with a Hypothesis toggle round-trip.

Drives ``ConfigLoader.get_cluster_observability_config`` /
``get_cluster_observability_enabled`` and the synth-time validator against a
MockApp/MockNode pair surfacing a hand-crafted CDK context. Covers:

- the on-by-default posture (the block is absent -> observability is enabled),
- the full default shape,
- deep-merge of a partial override (a single nested key does not wipe the rest),
- an explicit ``enabled: false`` opt-out,
- validation errors for malformed values (non-bool enabled, non-string sizes,
  non-bool alertmanager.enabled),
- a round-trip: whatever boolean the context carries is exactly what
  ``get_cluster_observability_enabled`` returns.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from gco.config.config_loader import (
    ConfigLoader,
    ConfigValidationError,
    prometheus_retention_size,
)
from gco.k8s_quantity import memory_bytes
from tests._config_fakes import ContextApp


def _base_context() -> dict[str, Any]:
    """A minimal, fully-valid context so ConfigLoader construction runs all
    validators (including the observability one) without tripping an
    unrelated required-field error."""
    return {
        "project_name": "gco",
        "deployment_regions": {
            "global": "us-east-2",
            "api_gateway": "us-east-2",
            "monitoring": "us-east-2",
            "regional": ["us-east-1"],
        },
        "kubernetes_version": "1.37",
        "resource_thresholds": {
            "cpu_threshold": 80,
            "memory_threshold": 85,
            "gpu_threshold": 90,
        },
        "global_accelerator": {
            "health_check_grace_period": 30,
            "health_check_interval": 30,
            "health_check_timeout": 5,
            "health_check_path": "/api/v1/health",
        },
        "alb_config": {
            "health_check_interval": 30,
            "health_check_timeout": 5,
            "healthy_threshold": 2,
            "unhealthy_threshold": 2,
        },
        "manifest_processor": {
            "image": "gco/manifest-processor:latest",
            "replicas": 3,
            "resource_limits": {"cpu": "1000m", "memory": "2Gi"},
        },
        "job_validation_policy": {
            "allowed_namespaces": ["default", "gco-jobs"],
            "resource_quotas": {
                "max_cpu_per_manifest": "10",
                "max_memory_per_manifest": "32Gi",
                "max_gpu_per_manifest": 4,
            },
        },
        "api_gateway": {
            "throttle_rate_limit": 1000,
            "throttle_burst_limit": 2000,
            "log_level": "INFO",
            "metrics_enabled": True,
            "tracing_enabled": True,
        },
        "tags": {"Environment": "test"},
    }


def _loader(observability: dict[str, Any] | None = None) -> ConfigLoader:
    ctx = _base_context()
    if observability is not None:
        ctx["cluster_observability"] = observability
    return ConfigLoader(ContextApp(ctx))


# --- defaults / on-by-default ------------------------------------------------


def test_absent_block_defaults_to_enabled() -> None:
    cfg = _loader().get_cluster_observability_config()
    assert cfg["enabled"] is True


def test_absent_block_returns_full_default_shape() -> None:
    cfg = _loader().get_cluster_observability_config()
    assert cfg["grafana"] == {
        "persistence_size": "10Gi",
        "admin_password_rotation_schedule": "0 4 1 * *",
    }
    assert cfg["prometheus"]["persistence_size"] == "50Gi"
    assert cfg["prometheus"]["retention"] == "15d"
    assert cfg["alertmanager"]["enabled"] is True
    assert cfg["alertmanager"]["persistence_size"] == "5Gi"


def test_enabled_wrapper_matches_config() -> None:
    loader = _loader()
    assert loader.get_cluster_observability_enabled() is True
    assert (
        loader.get_cluster_observability_enabled()
        == loader.get_cluster_observability_config()["enabled"]
    )


# --- deep-merge of partial overrides ----------------------------------------


def test_partial_override_preserves_other_subblock_defaults() -> None:
    """Overriding one nested key must not drop the sub-block's other defaults."""
    cfg = _loader({"prometheus": {"retention": "30d"}}).get_cluster_observability_config()
    assert cfg["prometheus"]["retention"] == "30d"
    # persistence_size default survives the partial override.
    assert cfg["prometheus"]["persistence_size"] == "50Gi"
    # untouched sub-blocks keep their defaults.
    assert cfg["grafana"]["persistence_size"] == "10Gi"
    assert cfg["enabled"] is True


def test_explicit_disable_opts_out() -> None:
    cfg = _loader({"enabled": False}).get_cluster_observability_config()
    assert cfg["enabled"] is False
    # sub-block defaults are still populated even when disabled.
    assert cfg["prometheus"]["retention"] == "15d"


# --- validation --------------------------------------------------------------


def test_non_bool_enabled_is_rejected() -> None:
    with pytest.raises(
        ConfigValidationError, match=re.escape("cluster_observability.enabled must be a bool")
    ):
        _loader({"enabled": "yes"})


def test_non_string_persistence_size_is_rejected() -> None:
    with pytest.raises(
        ConfigValidationError, match="persistence_size must be a positive Kubernetes quantity"
    ):
        _loader({"prometheus": {"persistence_size": 50}})


@pytest.mark.parametrize("sub_block", ["grafana", "prometheus", "alertmanager", "mlflow"])
@pytest.mark.parametrize("size", ["10GB", "10 Gi", "-1Gi", "0", "", "lots"])
def test_volume_sizes_must_be_positive_quantities(sub_block: str, size: str) -> None:
    """The sizes render into PVC requests; a typo used to fail the Helm install."""
    with pytest.raises(
        ConfigValidationError,
        match=re.escape(
            f"cluster_observability.{sub_block}.persistence_size must be a positive Kubernetes "
            "quantity string"
        ),
    ):
        _loader({sub_block: {"persistence_size": size}})


@pytest.mark.parametrize("size", ["10Gi", "500Mi", "1Ti", "20G"])
def test_volume_sizes_in_any_kubernetes_unit_are_accepted(size: str) -> None:
    cfg = _loader({"prometheus": {"persistence_size": size}}).get_cluster_observability_config()
    assert cfg["prometheus"]["persistence_size"] == size


# --- Prometheus size limit (prometheusSpec.retentionSize) --------------------
#
# The regional stack derives the limit from prometheus.persistence_size, so a
# large cluster deletes its oldest blocks before the volume fills instead of
# failing writes until `retention` passes. This is the ByteSize pattern of the
# pinned Prometheus Operator's Prometheus CRD (PROMETHEUS_OPERATOR_VERSION in
# lambda/helm-installer/handler.py), searched as an OpenAPI pattern is.
_OPERATOR_BYTE_SIZE_PATTERN = re.compile(r"(^0|([0-9]*[.])?[0-9]+((K|M|G|T|E|P)i?)?B)$")


@pytest.mark.parametrize(
    ("persistence_size", "retention_size"),
    [
        ("50Gi", "40960MiB"),  # the default volume keeps 40 GiB of blocks
        ("100Gi", "81920MiB"),
        ("500Mi", "400MiB"),
        ("1Ti", "838860MiB"),  # 838860.8 MiB, rounded down
        ("20G", "15258MiB"),  # decimal units: 16e9 bytes
        ("1", "1MiB"),  # never 0, which Prometheus reads as no limit
    ],
)
def test_prometheus_size_limit_is_80_percent_of_the_volume_in_whole_mebibytes(
    persistence_size: str, retention_size: str
) -> None:
    assert prometheus_retention_size(persistence_size) == retention_size
    assert _OPERATOR_BYTE_SIZE_PATTERN.search(retention_size)


@given(
    number=st.integers(min_value=2, max_value=10**6),
    suffix=st.sampled_from(["Mi", "Gi", "Ti", "M", "G", "T"]),
)
def test_every_volume_the_validator_accepts_renders_a_size_limit_within_80_percent(
    number: int, suffix: str
) -> None:
    """A size the validator accepts never fails at render time, and the limit
    is the largest whole MiB count that Prometheus, reading MiB as 2**20
    bytes, keeps within 80% of the volume."""
    persistence_size = f"{number}{suffix}"
    _loader({"prometheus": {"persistence_size": persistence_size}})
    rendered = prometheus_retention_size(persistence_size)
    assert _OPERATOR_BYTE_SIZE_PATTERN.search(rendered)
    mebibytes = int(rendered.removesuffix("MiB"))
    volume = memory_bytes(persistence_size)
    assert mebibytes * 2**20 * 100 <= volume * 80 < (mebibytes + 1) * 2**20 * 100


@pytest.mark.parametrize("persistence_size", ["50GB", "50 Gi", "-1Gi", "lots", None])
def test_prometheus_size_limit_refuses_what_the_validator_refuses(persistence_size: object) -> None:
    with pytest.raises(ValueError, match=r"is not a Kubernetes quantity|is negative"):
        prometheus_retention_size(persistence_size)
    with pytest.raises(ConfigValidationError, match="must be a positive Kubernetes quantity"):
        _loader({"prometheus": {"persistence_size": persistence_size}})


def test_empty_retention_is_rejected() -> None:
    with pytest.raises(ConfigValidationError, match="retention must be a non-empty string"):
        _loader({"prometheus": {"retention": "   "}})


def test_non_bool_alertmanager_enabled_is_rejected() -> None:
    with pytest.raises(
        ConfigValidationError,
        match=re.escape("cluster_observability.alertmanager.enabled must be a bool"),
    ):
        _loader({"alertmanager": {"enabled": 1}})


def test_custom_rotation_schedule_passes_validation() -> None:
    cfg = _loader(
        {"grafana": {"admin_password_rotation_schedule": "30 2 * * 0"}}
    ).get_cluster_observability_config()
    assert cfg["grafana"]["admin_password_rotation_schedule"] == "30 2 * * 0"
    # Partial override keeps the other grafana defaults.
    assert cfg["grafana"]["persistence_size"] == "10Gi"


#: What the loader says about a cdk.json that still sets grafana.admin_user.
_RETIRED_ADMIN_USER_WARNING = (
    "cluster_observability.grafana.admin_user is deprecated and ignored: it was never "
    "applied: nothing passes it to Grafana, which creates its admin account from the chart's "
    "Secret (user admin) the first time it starts on an empty database. Remove it from "
    "cdk.json; 'gco monitoring users list' shows the real Grafana users."
)


@pytest.mark.parametrize("value", ["admin", "ops-admin", "", 7])
def test_retired_admin_user_warns_and_is_passed_through_unread(value: object) -> None:
    loader = _loader({"grafana": {"admin_user": value}})
    assert _RETIRED_ADMIN_USER_WARNING in loader.warnings
    grafana = loader.get_cluster_observability_config()["grafana"]
    # As written, like every deprecated key; the defaults no longer carry it.
    assert grafana["admin_user"] == value
    assert grafana["persistence_size"] == "10Gi"


def test_a_grafana_block_without_admin_user_draws_no_warning() -> None:
    loader = _loader({"grafana": {"persistence_size": "20Gi"}})
    assert not any(w.startswith("cluster_observability.") for w in loader.warnings)


def test_non_five_field_rotation_schedule_is_rejected() -> None:
    with pytest.raises(
        ConfigValidationError, match="admin_password_rotation_schedule must be a 5-field cron"
    ):
        _loader({"grafana": {"admin_password_rotation_schedule": "0 4 1 *"}})


def test_non_string_rotation_schedule_is_rejected() -> None:
    with pytest.raises(
        ConfigValidationError, match="admin_password_rotation_schedule must be a 5-field cron"
    ):
        _loader({"grafana": {"admin_password_rotation_schedule": 12345}})


@pytest.mark.parametrize(
    ("mlflow", "message"),
    [
        (False, "cluster_observability.mlflow must be an object, got bool"),
        (
            {"enable": True},
            "cluster_observability.mlflow contains unknown key(s): "
            "cluster_observability.mlflow.enable",
        ),
        (
            {"persistence_size": 10},
            "cluster_observability.mlflow.persistence_size must be a positive Kubernetes "
            "quantity string such as '10Gi', got 10 (it is not a string)",
        ),
        (
            {"persistence_size": " "},
            "cluster_observability.mlflow.persistence_size must be a positive Kubernetes",
        ),
    ],
)
def test_malformed_mlflow_sub_block_is_rejected(mlflow: object, message: str) -> None:
    with pytest.raises(ConfigValidationError, match=re.escape(message)):
        _loader({"mlflow": mlflow})


@pytest.mark.parametrize("enabled", [True, False])
def test_mlflow_flag_is_read_as_written(enabled: bool) -> None:
    loader = _loader({"mlflow": {"enabled": enabled, "persistence_size": "20Gi"}})
    assert loader.get_mlflow_enabled() is enabled
    assert loader.get_cluster_observability_config()["mlflow"]["persistence_size"] == "20Gi"


def test_wellformed_block_passes_validation() -> None:
    # Construction (which runs the validator) must not raise.
    cfg = _loader(
        {
            "enabled": True,
            "grafana": {"persistence_size": "20Gi"},
            "prometheus": {"persistence_size": "100Gi", "retention": "30d"},
            "alertmanager": {"enabled": False, "persistence_size": "2Gi"},
        }
    ).get_cluster_observability_config()
    assert cfg["grafana"]["persistence_size"] == "20Gi"
    assert cfg["alertmanager"]["enabled"] is False


# --- round-trip property -----------------------------------------------------


@given(enabled=st.booleans())
def test_enabled_flag_round_trips(enabled: bool) -> None:
    """Whatever boolean the context carries is exactly what the getter returns."""
    loader = _loader({"enabled": enabled})
    assert loader.get_cluster_observability_enabled() is enabled
