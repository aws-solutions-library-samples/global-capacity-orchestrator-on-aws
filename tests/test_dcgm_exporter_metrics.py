"""DCGM exporter metric names, units and configuration in
`lambda/kubectl-applier-simple/manifests/`. Holds the table of every field
dcgm-exporter 4.9.0 and 4.10.0 renamed to its DCGM 4.7 name, with the unit
changes, and fails if any tracked file outside the upgrade notes names an
old field, so a later bump cannot bring one back. Pins that the exporter
reads GCO's own `config.yaml` (not the image's default config), that it
names the mounted device-only counter file and the variables earlier releases
set restate it (a strategic merge keeps them), that every label source is off
because none of their sockets is mounted, that the hostname label is the node
name, and that the GPU dashboard queries only collected fields and converts
ratios and bytes back to the percent and MiB its panel titles name.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MANIFESTS_DIR = PROJECT_ROOT / "lambda" / "kubectl-applier-simple" / "manifests"
EXPORTER_MANIFEST = MANIFESTS_DIR / "50-dcgm-exporter.yaml"
DASHBOARD_MANIFEST = MANIFESTS_DIR / "post-helm-grafana-dashboards.yaml"

#: Old DCGM field name -> (DCGM 4.7 name the exporter uses now, unit change).
#: The 23 default and profiling-preset fields dcgm-exporter 4.9.0 renamed,
#: then the four profiling fields 4.10.0 renamed. Source: the deprecation
#: notes and aliases in DCGM's dcgm_fields.h (go-dcgm v1.4801.1) for the rows
#: of the 4.8.4 counter files, and the 4.10.0 default-counters.csv.
RENAMED_DCGM_FIELDS: dict[str, tuple[str, str | None]] = {
    # dcgm-exporter 4.9.0
    "DCGM_FI_DEV_SM_CLOCK": ("DCGM_FI_DEV_SM_CLOCK_HERTZ", "MHz to hertz"),
    "DCGM_FI_DEV_MEM_CLOCK": ("DCGM_FI_DEV_MEMORY_CLOCK_HERTZ", "MHz to hertz"),
    "DCGM_FI_DEV_MEMORY_TEMP": ("DCGM_FI_DEV_MEMORY_TEMP_CELSIUS", None),
    "DCGM_FI_DEV_GPU_TEMP": ("DCGM_FI_DEV_GPU_TEMP_CELSIUS", None),
    "DCGM_FI_DEV_POWER_USAGE": ("DCGM_FI_DEV_BOARD_POWER_WATTS", None),
    "DCGM_FI_DEV_TOTAL_ENERGY_CONSUMPTION": (
        "DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL",
        "millijoules to joules",
    ),
    "DCGM_FI_DEV_PCIE_REPLAY_COUNTER": ("DCGM_FI_DEV_PCIE_REPLAY_TOTAL", None),
    "DCGM_FI_DEV_GPU_UTIL": ("DCGM_FI_DEV_GPU_UTIL_RATIO", "percent to 0-1 ratio"),
    "DCGM_FI_DEV_MEM_COPY_UTIL": ("DCGM_FI_DEV_MEMORY_UTIL_RATIO", "percent to 0-1 ratio"),
    "DCGM_FI_DEV_ENC_UTIL": ("DCGM_FI_DEV_ENC_UTIL_RATIO", "percent to 0-1 ratio"),
    "DCGM_FI_DEV_DEC_UTIL": ("DCGM_FI_DEV_DEC_UTIL_RATIO", "percent to 0-1 ratio"),
    "DCGM_FI_DEV_XID_ERRORS": ("DCGM_FI_DEV_XID_ERROR", None),
    "DCGM_FI_DEV_FB_FREE": ("DCGM_FI_DEV_FB_FREE_BYTES", "MiB to bytes"),
    "DCGM_FI_DEV_FB_USED": ("DCGM_FI_DEV_FB_USED_BYTES", "MiB to bytes"),
    "DCGM_FI_DEV_FB_RESERVED": ("DCGM_FI_DEV_FB_RESERVED_BYTES", "MiB to bytes"),
    "DCGM_FI_DEV_NVLINK_BANDWIDTH_TOTAL": (
        "DCGM_FI_DEV_NVLINK_THROUGHPUT_BYTES_PER_SECOND",
        "MB/s to bytes per second",
    ),
    "DCGM_FI_DEV_UNCORRECTABLE_REMAPPED_ROWS": ("DCGM_FI_DEV_ROW_REMAP_UNCORRECTABLE_TOTAL", None),
    "DCGM_FI_DEV_CORRECTABLE_REMAPPED_ROWS": ("DCGM_FI_DEV_ROW_REMAP_CORRECTABLE_TOTAL", None),
    "DCGM_FI_DEV_ROW_REMAP_FAILURE": ("DCGM_FI_DEV_ROW_REMAP_FAILED", None),
    "DCGM_FI_DRIVER_VERSION": ("DCGM_FI_SYSTEM_DRIVER_VERSION", None),
    "DCGM_FI_PROF_GR_ENGINE_ACTIVE": ("DCGM_FI_PROF_GR_ENGINE_UTIL_RATIO", None),
    "DCGM_FI_PROF_PIPE_TENSOR_ACTIVE": ("DCGM_FI_PROF_TENSOR_UTIL_RATIO", None),
    "DCGM_FI_PROF_DRAM_ACTIVE": ("DCGM_FI_PROF_DRAM_UTIL_RATIO", None),
    # dcgm-exporter 4.10.0
    "DCGM_FI_PROF_PCIE_TX_BYTES": ("DCGM_FI_PROF_PCIE_TX_BYTES_PER_SECOND", None),
    "DCGM_FI_PROF_PCIE_RX_BYTES": ("DCGM_FI_PROF_PCIE_RX_BYTES_PER_SECOND", None),
    "DCGM_FI_PROF_NVLINK_TX_BYTES": ("DCGM_FI_PROF_NVLINK_TX_BYTES_PER_SECOND", None),
    "DCGM_FI_PROF_NVLINK_RX_BYTES": ("DCGM_FI_PROF_NVLINK_RX_BYTES_PER_SECOND", None),
}

#: Files that name old fields on purpose: this table, and the upgrade note
#: that maps the old names to the new ones for operators' own queries.
_FILES_THAT_NAME_OLD_FIELDS = frozenset(
    {"tests/test_dcgm_exporter_metrics.py", "docs/UPGRADING.md"}
)

_FIELD_TOKEN_RE = re.compile(r"DCGM_FI_[A-Z0-9_]+")
_MIB = 1024 * 1024


def _old_field_names(text: str) -> list[str]:
    """Every whole DCGM field token in ``text`` that names a renamed field."""
    return [token for token in _FIELD_TOKEN_RE.findall(text) if token in RENAMED_DCGM_FIELDS]


def _documents(path: Path) -> list[dict[str, Any]]:
    text = re.sub(r"\{\{[A-Z0-9_]+\}\}", "placeholder", path.read_text(encoding="utf-8"))
    return [doc for doc in yaml.safe_load_all(text) if isinstance(doc, dict)]


def _exporter_object(kind: str) -> dict[str, Any]:
    (obj,) = [doc for doc in _documents(EXPORTER_MANIFEST) if doc["kind"] == kind]
    return obj


def _counter_fields() -> list[str]:
    csv = _exporter_object("ConfigMap")["data"]["device-counters.csv"]
    return [line.split(",")[0].strip() for line in csv.splitlines() if line.strip()]


def _gpu_dashboard() -> dict[str, Any]:
    (configmap,) = [
        doc
        for doc in _documents(DASHBOARD_MANIFEST)
        if doc["metadata"]["name"] == "gco-dashboard-gpu"
    ]
    return json.loads(configmap["data"]["gco-gpu-dcgm.json"])


def _container() -> dict[str, Any]:
    (container,) = _exporter_object("DaemonSet")["spec"]["template"]["spec"]["containers"]
    return container


def test_rename_table_matches_the_release_notes() -> None:
    """23 fields in 4.9.0, eleven with a new unit, then four in 4.10.0."""
    assert len(RENAMED_DCGM_FIELDS) == 27
    assert sum(unit is not None for _, unit in RENAMED_DCGM_FIELDS.values()) == 11
    new_names = [new for new, _ in RENAMED_DCGM_FIELDS.values()]
    assert len(set(new_names)) == len(new_names)
    assert not set(new_names) & set(RENAMED_DCGM_FIELDS)


def test_old_field_matcher_reads_whole_tokens() -> None:
    """A new name that extends an old one is not an old name."""
    assert _old_field_names("DCGM_FI_DEV_GPU_UTIL_RATIO * 100") == []
    assert _old_field_names("rate(DCGM_FI_DEV_GPU_UTIL[5m])") == ["DCGM_FI_DEV_GPU_UTIL"]


def test_no_tracked_file_names_a_renamed_dcgm_field() -> None:
    """No tracked file outside the upgrade notes names a field DCGM renamed."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=PROJECT_ROOT, check=True, capture_output=True, text=True
    ).stdout
    offenders: dict[str, list[str]] = {}
    for name in filter(None, listed.split("\0")):
        path = PROJECT_ROOT / name
        if name in _FILES_THAT_NAME_OLD_FIELDS or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        found = _old_field_names(text)
        if found:
            offenders[name] = sorted(set(found))
    assert offenders == {}, (
        "Use the DCGM 4.7 names dcgm-exporter 4.9+ collects "
        f"(old -> new in RENAMED_DCGM_FIELDS): {offenders}"
    )


def test_counter_file_collects_current_device_fields() -> None:
    """The curated counter file has GCO's eight device fields under their new names."""
    fields = _counter_fields()
    assert fields == [
        "DCGM_FI_DEV_GPU_UTIL_RATIO",
        "DCGM_FI_DEV_MEMORY_UTIL_RATIO",
        "DCGM_FI_DEV_FB_USED_BYTES",
        "DCGM_FI_DEV_FB_FREE_BYTES",
        "DCGM_FI_DEV_GPU_TEMP_CELSIUS",
        "DCGM_FI_DEV_BOARD_POWER_WATTS",
        "DCGM_FI_DEV_SM_CLOCK_HERTZ",
        "DCGM_FI_DEV_MEMORY_CLOCK_HERTZ",
    ]
    assert all(field.startswith("DCGM_FI_DEV_") for field in fields)


def test_exporter_reads_gcos_config_and_counter_file() -> None:
    """GCO's config.yaml replaces the image default and names the mounted counter file."""
    container = _container()
    env = {item["name"]: item for item in container["env"]}
    assert env["DCGM_EXPORTER_CONFIG_FILE"]["value"] == "/etc/dcgm-gco/config.yaml"
    assert "args" not in container and "command" not in container
    (mount,) = container["volumeMounts"]
    assert mount["mountPath"] == "/etc/dcgm-gco"
    (volume,) = _exporter_object("DaemonSet")["spec"]["template"]["spec"]["volumes"]
    assert volume["name"] == mount["name"]
    assert volume["configMap"]["name"] == _exporter_object("ConfigMap")["metadata"]["name"]

    config = yaml.safe_load(_exporter_object("ConfigMap")["data"]["config.yaml"])
    assert config["version"] == 2
    (metrics,) = config["metrics"]
    assert metrics["file"] == f"{mount['mountPath']}/device-counters.csv"
    listen = config["outputs"]["prometheus"]["listen"]
    (port,) = container["ports"]
    assert listen == f":{port['containerPort']}"


def test_restated_variables_agree_with_the_config_file() -> None:
    """Variables override config.yaml, so each one earlier releases set must say the same.

    The applier strategic-merges DaemonSets, which keeps env entries a manifest
    drops, so an upgraded cluster still carries LISTEN, KUBERNETES and
    COLLECTORS; the manifest restates them instead of dropping them.
    """
    env = {item["name"]: item.get("value") for item in _container()["env"]}
    config = yaml.safe_load(_exporter_object("ConfigMap")["data"]["config.yaml"])
    (metrics,) = config["metrics"]
    restated = {name: value for name, value in env.items() if name.startswith("DCGM_EXPORTER_")}
    assert restated == {
        "DCGM_EXPORTER_CONFIG_FILE": "/etc/dcgm-gco/config.yaml",
        "DCGM_EXPORTER_LISTEN": config["outputs"]["prometheus"]["listen"],
        "DCGM_EXPORTER_KUBERNETES": str(metrics["enrichment"]["kubernetes"]).lower(),
        "DCGM_EXPORTER_COLLECTORS": metrics["file"],
    }


def test_every_label_source_is_off_without_its_socket() -> None:
    """A source set to true fails startup when its socket is missing; none is mounted."""
    config = yaml.safe_load(_exporter_object("ConfigMap")["data"]["config.yaml"])
    (metrics,) = config["metrics"]
    assert metrics["enrichment"] == {
        "kubernetes": False,
        "container": False,
        "dra": False,
        "hpc_jobs": False,
    }
    volumes = _exporter_object("DaemonSet")["spec"]["template"]["spec"]["volumes"]
    assert all("hostPath" not in volume for volume in volumes)


def test_hostname_label_is_the_node_name() -> None:
    """NODE_NAME feeds the exporter's hostname label, which the dashboard legends show."""
    env = {item["name"]: item for item in _container()["env"]}
    assert env["NODE_NAME"]["valueFrom"] == {"fieldRef": {"fieldPath": "spec.nodeName"}}
    legends = [
        target["legendFormat"]
        for panel in _gpu_dashboard()["panels"]
        for target in panel["targets"]
    ]
    assert legends and all("{{hostname}}" in legend for legend in legends)
    assert not any("{{Hostname}}" in legend for legend in legends)


def test_dashboard_queries_only_collected_fields() -> None:
    """Every DCGM field a GPU panel queries is in the counter file."""
    collected = set(_counter_fields())
    queried = {
        token
        for panel in _gpu_dashboard()["panels"]
        for target in panel["targets"]
        for token in _FIELD_TOKEN_RE.findall(target["expr"])
    }
    assert queried and queried <= collected, queried - collected


@pytest.mark.parametrize(
    ("title", "expr"),
    [
        ("GPU Utilization (%)", "DCGM_FI_DEV_GPU_UTIL_RATIO * 100"),
        ("GPU Framebuffer Memory Used (MiB)", f"DCGM_FI_DEV_FB_USED_BYTES / {_MIB}"),
        ("GPU Temperature (C)", "DCGM_FI_DEV_GPU_TEMP_CELSIUS"),
        ("GPU Power Draw (W)", "DCGM_FI_DEV_BOARD_POWER_WATTS"),
    ],
)
def test_dashboard_panels_keep_their_units(title: str, expr: str) -> None:
    """Ratios and bytes are converted back to the percent and MiB the titles name."""
    exprs = {
        panel["title"]: [target["expr"] for target in panel["targets"]]
        for panel in _gpu_dashboard()["panels"]
    }
    assert exprs[title] == [expr]
