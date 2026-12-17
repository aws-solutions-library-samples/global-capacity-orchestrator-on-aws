"""The cdk.json feature blocks that ``gco stacks`` commands read and change.

``get_*_config`` returns a block over its defaults, with a Region's
``<feature>_regions`` overlay when a Region is given: FSx for Lustre, AWS PCS,
SageMaker HyperPod, the EKS cluster endpoint, Valkey, Aurora, analytics and
cluster observability. ``update_*_config`` rewrites only the keys it is given,
under the cdk.json transaction lock.
"""

from __future__ import annotations

import stat
from collections.abc import Iterable
from typing import Any

from gco.fsx_data_repository_associations import resolve_data_repository_associations

from .cdk_json import _atomic_write_bytes, _config_mutation_lock, _find_cdk_json, serialize_cdk_json

# =============================================================================
# Feature toggle helpers
# =============================================================================

# The defaults ``gco stacks fsx status`` shows and the block
# ``gco stacks fsx enable`` creates when cdk.json has none. Each is
# ConfigLoader's default for its key, as for the other blocks here
# (tests/test_feature_toggles.py checks they agree). The default SCRATCH_2
# type takes no per-unit storage throughput, so none is written; PERSISTENT
# types get theirs from the command (see gco/fsx_lustre_config.py).
_FSX_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "storage_capacity_gib": 1200,
    "deployment_type": "SCRATCH_2",
    "file_system_type_version": "2.15",
    "data_compression_type": "LZ4",
    "import_path": None,
    "export_path": None,
    "auto_import_policy": "NEW_CHANGED_DELETED",
    "data_repository_associations": [],
}


def get_fsx_config(region: str | None = None) -> dict[str, Any]:
    """Get current FSx for Lustre configuration from cdk.json.

    ``data_repository_associations`` comes back validated, each association
    with its defaults filled in, as the regional stack deploys it (a Region's
    overlay that sets the list replaces the global one).

    Args:
        region: Optional region to get config for. If provided, checks for
                region-specific overrides first.

    Returns:
        FSx configuration dictionary

    Raises:
        gco.fsx_data_repository_associations.FsxConfigError: the associations are not valid.
    """
    config = _get_feature_config("fsx_lustre", _FSX_DEFAULTS, region)
    config["data_repository_associations"] = resolve_data_repository_associations(
        config["data_repository_associations"], "data_repository_associations"
    )
    return config


def update_fsx_config(
    settings: dict[str, Any], region: str | None = None, *, remove: Iterable[str] = ()
) -> None:
    """Update FSx for Lustre configuration in cdk.json.

    Args:
        settings: FSx settings to update
        region: Optional region for region-specific config. If None, updates global config.
        remove: Keys to delete from the block written (see :func:`_update_feature_config`).
    """
    _update_feature_config("fsx_lustre", settings, _FSX_DEFAULTS, region, remove=remove)


_PCS_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "mode": "managed",
    "cluster_id": None,
    "endpoint_cidr": None,
}


def get_pcs_config(region: str | None = None) -> dict[str, Any]:
    """Get the raw AWS PCS block from cdk.json (``pcs`` with the region's ``pcs_regions`` overlay).

    The block as written, over defaults for ``enabled`` and the settings
    ``gco stacks pcs enable`` has options for (``mode``, ``cluster_id``,
    ``endpoint_cidr``). The ``identity`` and ``managed`` blocks take their
    defaults from :mod:`gco.pcs_config` when ``gco stacks pcs status``,
    ``enable`` and the preflight validate the whole block, so the block
    ``enable`` writes holds only what it sets.
    """
    return _get_feature_config("pcs", _PCS_DEFAULTS, region)


def update_pcs_config(settings: dict[str, Any], region: str | None = None) -> None:
    """Update the AWS PCS block in cdk.json (global, or the region's overlay)."""
    _update_feature_config("pcs", settings, _PCS_DEFAULTS, region)


_HYPERPOD_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "cluster_name": None,
    "availability_zone": None,
}


def get_hyperpod_config(region: str | None = None) -> dict[str, Any]:
    """Get the raw SageMaker HyperPod block from cdk.json (``hyperpod`` with the region's overlay).

    The block as written, over defaults for ``enabled`` and the cluster
    settings ``gco stacks hyperpod enable`` has options for
    (``cluster_name``, ``availability_zone``). ``node_recovery``,
    ``instance_groups``, ``queue`` and ``removal_policy`` take their defaults
    from :mod:`gco.hyperpod_config` when ``gco stacks hyperpod status``,
    ``enable`` and the preflight validate the whole block, so the block
    ``enable`` writes holds only what it sets.
    """
    return _get_feature_config("hyperpod", _HYPERPOD_DEFAULTS, region)


def update_hyperpod_config(settings: dict[str, Any], region: str | None = None) -> None:
    """Update the SageMaker HyperPod block in cdk.json (global, or the region's overlay)."""
    _update_feature_config("hyperpod", settings, _HYPERPOD_DEFAULTS, region)


# =============================================================================
# EKS cluster access configuration (endpoint mode + CIDR allowlist)
# =============================================================================

#: ConfigLoader.get_eks_cluster_config's defaults: the block
#: ``gco stacks eks endpoint set`` writes into a cdk.json without one.
_EKS_CLUSTER_DEFAULTS: dict[str, Any] = {
    "endpoint_access": "PRIVATE",
    "public_access_cidrs": [],
    "developer_access": [],
    "network_policy_enforcement": True,
}


def get_eks_cluster_config() -> dict[str, Any]:
    """Get the current eks_cluster configuration from cdk.json.

    Synth-time only: the values are read by ``gco/stacks/regional/eks.py``
    at the next deploy. There is no per-region override — the block applies
    to every regional cluster.
    """
    return _get_feature_config("eks_cluster", _EKS_CLUSTER_DEFAULTS, None)


def update_eks_cluster_config(settings: dict[str, Any]) -> None:
    """Update the eks_cluster configuration in cdk.json (config only)."""
    _update_feature_config("eks_cluster", settings, _EKS_CLUSTER_DEFAULTS, None)


# =============================================================================
# Generic feature toggle helpers (used by FSx, Valkey, Aurora, and future features)
# =============================================================================


def _get_feature_config(
    feature_key: str,
    default_config: dict[str, Any],
    region: str | None = None,
) -> dict[str, Any]:
    """Get configuration for a toggleable feature from cdk.json.

    The global block over ``default_config``, as ConfigLoader layers them:
    a sub-block the block writes (``cluster_observability.prometheus``) is
    merged over its default one, so a nested key it leaves out keeps its
    default. A Region's overlay patches the result.

    Args:
        feature_key: The cdk.json context key (e.g. "valkey", "aurora_pgvector").
        default_config: Default configuration values when the key is missing.
        region: Optional region for region-specific overrides.

    Returns:
        Merged configuration dictionary.
    """
    cdk_json_path = _find_cdk_json()
    if not cdk_json_path:
        raise RuntimeError("cdk.json not found")

    import json

    with open(cdk_json_path, encoding="utf-8") as f:
        cdk_config = json.load(f)

    global_config = cdk_config.get("context", {}).get(feature_key, default_config)
    over_defaults = {**default_config, **global_config}
    for key, default in default_config.items():
        if isinstance(default, dict) and isinstance(global_config.get(key), dict):
            over_defaults[key] = {**default, **global_config[key]}

    if region:
        region_key = f"{feature_key}_regions"
        region_overrides = cdk_config.get("context", {}).get(region_key, {})
        if region in region_overrides:
            # The overlay patches the global block, which keeps its defaults.
            merged = {**over_defaults, **region_overrides[region]}
            merged["region"] = region
            merged["is_region_specific"] = True
            return merged

    result = over_defaults
    result["is_region_specific"] = False
    return result


def _update_feature_config(
    feature_key: str,
    settings: dict[str, Any],
    default_config: dict[str, Any],
    region: str | None = None,
    *,
    remove: Iterable[str] = (),
) -> None:
    """Update configuration for a toggleable feature in cdk.json.

    A ``None`` in ``settings`` leaves that key as it is (``enabled`` excepted,
    which is always written); a key in ``remove`` is deleted from the block
    written, unless ``settings`` gives it a value. Deleting a key from a
    region's overlay makes the region inherit the global block's value.

    Args:
        feature_key: The cdk.json context key (e.g. "valkey", "aurora_pgvector").
        settings: Settings to update.
        default_config: Default configuration values when the key is missing.
        region: Optional region for region-specific config.
        remove: Keys to delete: settings a command leaves unset, so a value
            written earlier does not linger, and deprecated keys.
    """
    cdk_json_path = _find_cdk_json()
    if not cdk_json_path:
        raise RuntimeError("cdk.json not found")

    import json

    with _config_mutation_lock(cdk_json_path):
        with open(cdk_json_path, encoding="utf-8") as f:
            cdk_config = json.load(f)

        context = cdk_config.setdefault("context", {})
        if region:
            block = context.setdefault(f"{feature_key}_regions", {}).setdefault(region, {})
        else:
            block = context.setdefault(feature_key, {**default_config})
        for key, value in settings.items():
            if value is not None or key == "enabled":
                block[key] = value
        for key in remove:
            if settings.get(key) is None:
                block.pop(key, None)

        _atomic_write_bytes(
            cdk_json_path,
            serialize_cdk_json(cdk_config),
            mode=stat.S_IMODE(cdk_json_path.stat().st_mode),
        )


# =============================================================================
# Valkey configuration
# =============================================================================

_VALKEY_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "max_data_storage_gb": 5,
    "max_ecpu_per_second": 5000,
    "snapshot_retention_limit": 1,
}


def get_valkey_config(region: str | None = None) -> dict[str, Any]:
    """Get current Valkey Serverless configuration from cdk.json."""
    return _get_feature_config("valkey", _VALKEY_DEFAULTS, region)


def update_valkey_config(settings: dict[str, Any], region: str | None = None) -> None:
    """Update Valkey Serverless configuration in cdk.json."""
    _update_feature_config("valkey", settings, _VALKEY_DEFAULTS, region)


# =============================================================================
# Aurora pgvector configuration
# =============================================================================

_AURORA_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "min_acu": 0,
    "max_acu": 16,
    "backup_retention_days": 7,
    "deletion_protection": False,
}


def get_aurora_config(region: str | None = None) -> dict[str, Any]:
    """Get current Aurora pgvector configuration from cdk.json."""
    return _get_feature_config("aurora_pgvector", _AURORA_DEFAULTS, region)


def update_aurora_config(settings: dict[str, Any], region: str | None = None) -> None:
    """Update Aurora pgvector configuration in cdk.json."""
    _update_feature_config("aurora_pgvector", settings, _AURORA_DEFAULTS, region)


# =============================================================================
# Analytics environment configuration
# =============================================================================

_ANALYTICS_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "hyperpod": {"enabled": False},
    "canvas": {"enabled": False},
    "cognito": {"domain_prefix": None, "removal_policy": "destroy"},
    "efs": {"removal_policy": "destroy"},
}


def get_analytics_config() -> dict[str, Any]:
    """Get the analytics environment configuration from cdk.json.

    The analytics stack is single-region by construction (lives in the
    api-gateway region), so this helper does not accept a region argument.
    Returned dict is the defaults merged with any operator overrides from
    the ``context.analytics_environment`` block.
    """
    return _get_feature_config("analytics_environment", _ANALYTICS_DEFAULTS)


def update_analytics_config(settings: dict[str, Any]) -> None:
    """Update the analytics environment configuration in cdk.json.

    Mirrors ``update_valkey_config`` / ``update_aurora_config``: only the
    top-level keys in ``settings`` are written, and a sub-block among them
    (``hyperpod``, ``canvas``, ``cognito``, ``efs``) replaces the one in
    cdk.json whole. So ``gco analytics enable`` passes ``hyperpod`` and
    ``canvas`` rebuilt from the current ones and leaves ``cognito`` and
    ``efs`` out, which keeps ``cognito.removal_policy`` as it is.
    """
    _update_feature_config("analytics_environment", settings, _ANALYTICS_DEFAULTS)


# =============================================================================
# Cluster observability configuration
# =============================================================================

# Mirrors the on-by-default cdk.json cluster_observability block. Unlike the
# other feature toggles this one defaults to enabled=True: a stock deploy
# installs kube-prometheus-stack and the MLflow tracking server on every
# regional cluster and operators opt out. The CDK side reads/validates the
# same block, with the same defaults, via
# ConfigLoader.get_cluster_observability_config.
_CLUSTER_OBSERVABILITY_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "grafana": {
        "persistence_size": "10Gi",
        "admin_password_rotation_schedule": "0 4 1 * *",  # nosec B105  # cron schedule, not a password
    },
    "prometheus": {"persistence_size": "50Gi", "retention": "15d"},
    "alertmanager": {"enabled": True, "persistence_size": "5Gi"},
    "mlflow": {"enabled": True, "persistence_size": "10Gi"},
}


def get_cluster_observability_config() -> dict[str, Any]:
    """Get the cluster observability configuration from cdk.json.

    Observability is per-region (installed on every regional cluster) but the
    toggle itself is global, so this takes no region argument. Returns the
    defaults merged with any operator overrides from the
    ``context.cluster_observability`` block.
    """
    return _get_feature_config("cluster_observability", _CLUSTER_OBSERVABILITY_DEFAULTS)


def update_cluster_observability_config(settings: dict[str, Any]) -> None:
    """Update the cluster observability toggle in cdk.json.

    ``gco monitoring enable`` / ``disable`` pass ``{"enabled": True/False}``;
    the grafana, prometheus, alertmanager and mlflow sub-blocks are left
    untouched so an operator's sizing/retention/rotation overrides survive a
    disable/enable cycle.
    """
    _update_feature_config("cluster_observability", settings, _CLUSTER_OBSERVABILITY_DEFAULTS)


# =============================================================================
# Local Zones (cdk.json local_zones, gco stacks local-zones)
# =============================================================================


def _read_cdk_json() -> tuple[Any, dict[str, Any]]:
    cdk_json_path = _find_cdk_json()
    if not cdk_json_path:
        raise RuntimeError("cdk.json not found")
    import json

    with open(cdk_json_path, encoding="utf-8") as f:
        return cdk_json_path, json.load(f)


def get_local_zones_config() -> dict[str, Any]:
    """The cdk.json ``local_zones`` block validated (``enabled``, ``zones``) and the Regions.

    Adds ``regional``: the cdk.json ``deployment_regions.regional`` list each
    zone's Region must be in.
    """
    from gco.local_zones import LOCAL_ZONES_CONTEXT_KEY, validate_local_zones_config

    _, cdk_config = _read_cdk_json()
    context = cdk_config.get("context", {})
    regional = list((context.get("deployment_regions") or {}).get("regional") or [])
    config = validate_local_zones_config(context.get(LOCAL_ZONES_CONTEXT_KEY))
    return {**config, "regional": regional}


def local_zone_configuration_problem(zone: str) -> str | None:
    """Why cdk.json deploys no NodePools in ``zone``, or ``None`` when it deploys the zone.

    ``--local-zone`` pins every pod to the zone, so a zone the deployment has
    no NodePools in, such as one ``gco stacks local-zones remove`` took out,
    would leave the pods Pending for good. Also ``None`` outside any checkout,
    where there is no cdk.json to check the zone against.
    """
    if _find_cdk_json() is None:
        return None
    from gco.local_zones import LocalZonesConfigError, local_zones_for_region, parent_region

    region = parent_region(zone)
    if region is None:
        return f"{zone!r} is not a Local Zone name such as us-west-2-lax-1a"
    try:
        config = get_local_zones_config()
    except LocalZonesConfigError as exc:
        return f"cdk.json local_zones is invalid: {exc}"
    deployed = [entry["zone"] for entry in local_zones_for_region(config, region)]
    if zone in deployed:
        return None
    if not config["enabled"]:
        state = "is disabled"
    elif deployed:
        state = f"lists only {', '.join(deployed)} in {region}"
    else:
        state = f"lists no zone in {region}"
    return (
        f"{zone} is not one of this deployment's Local Zones (cdk.json local_zones "
        f"{state}), so no node could run a pod pinned there. Add it with "
        f"'gco stacks local-zones add {zone}' and deploy, or submit without --local-zone"
    )


def update_local_zones_config(enabled: bool, zones: list[dict[str, str]]) -> None:
    """Write the ``local_zones`` block, after validating it against cdk.json's Regions."""
    import json

    from gco.local_zones import LOCAL_ZONES_CONTEXT_KEY, validate_local_zones_config

    cdk_json_path = _find_cdk_json()
    if not cdk_json_path:
        raise RuntimeError("cdk.json not found")
    with _config_mutation_lock(cdk_json_path):
        with open(cdk_json_path, encoding="utf-8") as f:
            cdk_config = json.load(f)
        context = cdk_config.setdefault("context", {})
        block = context.get(LOCAL_ZONES_CONTEXT_KEY)
        block = dict(block) if isinstance(block, dict) else {}
        block.update({"enabled": enabled, "zones": zones})
        regional = (context.get("deployment_regions") or {}).get("regional") or []
        validate_local_zones_config(block, regions=regional)
        context[LOCAL_ZONES_CONTEXT_KEY] = block
        _atomic_write_bytes(
            cdk_json_path,
            serialize_cdk_json(cdk_config),
            mode=stat.S_IMODE(cdk_json_path.stat().st_mode),
        )
