"""`ConfigLoader.from_context` builds the same configuration from a plain mapping as `ConfigLoader(aws_cdk.App)` does from an App.

The stacks build the loader on their ``aws_cdk.App``; code without the AWS CDK
builds it on the context values with ``ConfigLoader.from_context``, and the
loader module imports nothing from ``aws_cdk``. Every configuration here is
loaded both ways and compared: the same error (type and message), or the same
warnings and the same answer from every getter. The configurations are the
shipped ``cdk.json``, every entry of the synthesis matrix, the released
``cdk.json`` fixtures, hand-picked edge cases (``null`` members, whole-number
floats, integer-like keys), and Hypothesis perturbations of the shipped file.
``as_app_context_value``, which reads a mapping the way the App returns its
context through jsii, is checked against a real App over random JSON values.
"""

from __future__ import annotations

import copy
import inspect
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from gco.config.config_loader import ConfigLoader, ConfigValidationError, as_app_context_value
from tests._cdk_app_builder import load_context
from tests._cdk_config_matrix import CONFIGS

ROOT = Path(__file__).resolve().parent.parent
SHIPPED_CONTEXT: dict[str, Any] = json.loads((ROOT / "cdk.json").read_text(encoding="utf-8"))[
    "context"
]
RELEASED_FIXTURES = sorted((ROOT / "tests" / "fixtures" / "cdk_json").glob("*.json"))

#: Getters that call AWS instead of reading the context.
_AWS_CALLING_GETTERS = frozenset({"get_available_regions", "validate_region_availability"})


def _outcome(call: Callable[..., Any], *args: Any) -> tuple[Any, ...]:
    try:
        return ("returned", call(*args))
    except Exception as exc:
        return ("raised", type(exc), str(exc))


def _answers(loader: ConfigLoader) -> dict[str, Any]:
    """The loader's warnings and what every context getter returns (or raises)."""
    answers: dict[str, Any] = {"warnings": list(loader.warnings)}
    regions = loader.get_regions()
    for name, method in inspect.getmembers(loader, inspect.ismethod):
        if name.startswith("_") or name in _AWS_CALLING_GETTERS or name == "from_context":
            continue
        parameters = list(inspect.signature(method).parameters.values())
        if not parameters:
            answers[name] = _outcome(method)
            continue
        (region_parameter,) = parameters  # the getters take at most a Region
        for region in [*regions, *([None] if region_parameter.default is None else [])]:
            answers[f"{name}({region})"] = _outcome(method, region)
    return answers


def _load_both_ways(context: dict[str, Any]) -> tuple[Any, Any]:
    """What each way of building the loader gives for ``context``."""

    def answers_of(build: Callable[[], ConfigLoader]) -> Any:
        try:
            loader = build()
        except ConfigValidationError as exc:
            return ("raised", str(exc))
        return _answers(loader)

    from_app = answers_of(lambda: ConfigLoader(cdk.App(context=copy.deepcopy(context))))
    from_mapping = answers_of(lambda: ConfigLoader.from_context(context))
    return from_app, from_mapping


def _with(path: str, value: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """``base`` (the shipped context) with the dotted ``path`` set to ``value``."""
    context = copy.deepcopy(SHIPPED_CONTEXT if base is None else base)
    *parents, leaf = path.split(".")
    block = context
    for part in parents:
        child = block.get(part)
        if not isinstance(child, dict):
            child = block[part] = {}
        block = child
    block[leaf] = value
    return context


# ---------------------------------------------------------------------------
# Import posture
# ---------------------------------------------------------------------------


def test_the_loader_imports_and_builds_without_aws_cdk() -> None:
    """A CLI installed without the ``cdk`` extra can load and validate cdk.json."""
    snippet = (
        "import importlib.abc, json, sys\n"
        "class Block(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path, target=None):\n"
        "        if name.split('.')[0] in ('aws_cdk', 'jsii', 'constructs'):\n"
        "            raise ImportError(f'{name} is not installed')\n"
        "sys.meta_path.insert(0, Block())\n"
        "import gco.config\n"
        "from gco.config.config_loader import ConfigLoader\n"
        "context = json.load(open('cdk.json', encoding='utf-8'))['context']\n"
        "loader = ConfigLoader.from_context(context)\n"
        "assert loader.get_regions(), loader\n"
        "assert not [m for m in sys.modules if m.split('.')[0] == 'aws_cdk']\n"
        "print('ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", snippet],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


# ---------------------------------------------------------------------------
# Both ways, over named configurations
# ---------------------------------------------------------------------------


def test_the_shipped_cdk_json_loads_the_same_both_ways() -> None:
    from_app, from_mapping = _load_both_ways(SHIPPED_CONTEXT)
    assert isinstance(from_app, dict), from_app
    assert from_mapping == from_app


@pytest.mark.parametrize(("name", "overrides"), CONFIGS, ids=[name for name, _ in CONFIGS])
def test_each_synthesis_matrix_configuration_loads_the_same_both_ways(
    name: str, overrides: dict[str, Any]
) -> None:
    from_app, from_mapping = _load_both_ways(load_context(overrides))
    assert from_mapping == from_app


@pytest.mark.parametrize(
    "fixture", RELEASED_FIXTURES, ids=[path.name for path in RELEASED_FIXTURES]
)
def test_each_released_cdk_json_loads_the_same_both_ways(fixture: Path) -> None:
    context = json.loads(fixture.read_text(encoding="utf-8"))["context"]
    from_app, from_mapping = _load_both_ways(context)
    assert isinstance(from_app, dict), from_app
    assert from_app["warnings"], "the released file is expected to draw deprecation warnings"
    assert from_mapping == from_app


_THRESHOLDS = SHIPPED_CONTEXT["resource_thresholds"]

#: Contexts whose values the App changes on the way (null members dropped,
#: whole-number floats read as ints), and errors at several depths.
_EDGE_CONTEXTS: list[tuple[str, dict[str, Any]]] = [
    # A null flag inside a block reads as absent, not as a non-boolean.
    ("null-stack-flag", _with("queue_processor.enabled", None)),
    # A null required key reads as missing.
    ("null-required-key", _with("manifest_processor.replicas", None)),
    # A null deprecated block or key draws no warning; a present one does.
    ("null-deprecated-block", _with("alb_config", None)),
    ("deprecated-block", _with("alb_config", {"enabled": True})),
    ("null-deprecated-key", _with("manifest_processor.image", None)),
    ("deprecated-key", _with("manifest_processor.image", "legacy:latest")),
    # A null unknown top-level key draws no warning; a present one does.
    ("null-unknown-key", _with("cluster_observabilty", None)),
    ("unknown-key", _with("cluster_observabilty", {"enabled": False})),
    # A null unknown key inside a block is not an unknown key.
    ("null-unknown-block-key", _with("cost_monitoring.reports.interval", None)),
    ("unknown-block-key", _with("cost_monitoring.reports.interval", 30)),
    # Whole-number floats read as integers; a fraction does not.
    (
        "whole-float-thresholds",
        _with("resource_thresholds", {key: float(value) for key, value in _THRESHOLDS.items()}),
    ),
    ("fractional-threshold", _with("resource_thresholds.cpu_threshold", 80.5)),
    ("whole-float-replicas", _with("manifest_processor.replicas", 3.0)),
    ("whole-float-sample-ratio", _with("tracing.sample_ratio", 1.0)),
    # Null members of nested feature blocks.
    ("null-pcs-sub-block", _with("pcs", {"enabled": False, "managed": None})),
    ("null-slurm-sub-block", _with("helm.slurm", {"enabled": False, "storage": None})),
    # Per-Region overlays: a null entry, a typo'd Region, a staged Region.
    ("null-region-overlay", _with("fsx_lustre_regions", {"us-east-1": None})),
    ("typo-region-overlay", _with("fsx_lustre_regions", {"us-east1": {"enabled": True}})),
    ("staged-region-overlay", _with("fsx_lustre_regions", {"eu-west-1": {"enabled": True}})),
    # Integer-like keys come first in JavaScript; the error names the same key.
    ("integer-like-keys", _with("tags", {"b": "x", "10": 1, "2": 2})),
    # Run-scoped --context strings, as the CDK CLI passes them.
    ("context-strings", _with("tracing_overrides", '{"sample_ratio": 1}')),
    ("bad-context-string", _with("feature_enabled_overrides", "pcs,nope")),
    ("control-plane-only", _with("gco:control-plane-only", "true")),
    # Shapes: a scalar block, a bad tag value, a bad project name.
    ("scalar-block", _with("cluster_observability", False)),
    ("non-string-tag", _with("tags.Owner", 7)),
    ("bad-project-name", _with("project_name", "Not_Valid")),
    (
        "missing-required-block",
        {k: v for k, v in SHIPPED_CONTEXT.items() if k != "resource_thresholds"},
    ),
]


@pytest.mark.parametrize(
    ("name", "context"), _EDGE_CONTEXTS, ids=[name for name, _ in _EDGE_CONTEXTS]
)
def test_edge_case_contexts_load_the_same_both_ways(name: str, context: dict[str, Any]) -> None:
    from_app, from_mapping = _load_both_ways(context)
    assert from_mapping == from_app


def test_the_edge_cases_cover_errors_and_warnings() -> None:
    """The table above exercises the error path and the warning path, not only success."""
    outcomes = {name: _load_both_ways(context)[1] for name, context in _EDGE_CONTEXTS}
    assert outcomes["null-required-key"] == (
        "raised",
        "manifest_processor.replicas is required",
    )
    assert isinstance(outcomes["null-stack-flag"], dict)
    assert not outcomes["null-deprecated-block"]["warnings"]
    assert outcomes["deprecated-block"]["warnings"]
    assert not outcomes["null-unknown-key"]["warnings"]
    assert outcomes["unknown-key"]["warnings"]
    assert isinstance(outcomes["whole-float-thresholds"], dict)
    assert outcomes["fractional-threshold"][0] == "raised"
    assert outcomes["integer-like-keys"] == ("raised", "tags.2 must be a string, got 2")


# ---------------------------------------------------------------------------
# Both ways, over random perturbations of the shipped cdk.json
# ---------------------------------------------------------------------------

#: Paths of the shipped file a perturbation sets, across the loader's checks.
_PATHS = (
    "project_name",
    "kubernetes_version",
    "tags.Team",
    "deployment_regions.regional",
    "resource_thresholds.cpu_threshold",
    "resource_thresholds.pending_pods_threshold",
    "global_accelerator.health_check_interval",
    "global_accelerator.traffic_dial.enabled",
    "manifest_processor.replicas",
    "manifest_processor.autoscaling",
    "queue_processor.enabled",
    "api_gateway.ip_address_type",
    "eks_cluster.endpoint_access",
    "valkey.enabled",
    "fsx_lustre.storage_capacity_gib",
    "tracing.sample_ratio",
    "cluster_observability.mlflow",
    "cost_monitoring.reports",
    "helm.kueue.enabled",
    "helm.slurm",
    "pcs.enabled",
    "hyperpod",
    "historical.retention_days",
    "inference_proxy.min_replicas",
    "backend_tls.leaf_validity_days",
    "resource_quota.max_gpu",
    "alb_config",
    "an_unknown_block",
)
_JSON_SCALARS = (
    st.none()
    | st.booleans()
    | st.integers(-3, 400)
    | st.integers(-3, 400).map(float)
    | st.floats(-2, 2)
    | st.sampled_from(["", "true", "false", "us-east-1", "1.37", "monitor", "x"])
)
_JSON_VALUES = st.recursive(
    _JSON_SCALARS,
    lambda children: (
        st.lists(children, max_size=3)
        | st.dictionaries(st.sampled_from(["enabled", "a", "10"]), children, max_size=3)
    ),
    max_leaves=6,
)


@settings(max_examples=60, deadline=None)
@given(path=st.sampled_from(_PATHS), value=_JSON_VALUES)
def test_any_perturbation_of_the_shipped_file_loads_the_same_both_ways(
    path: str, value: Any
) -> None:
    from_app, from_mapping = _load_both_ways(_with(path, value))
    assert from_mapping == from_app


# ---------------------------------------------------------------------------
# as_app_context_value against a real App
# ---------------------------------------------------------------------------

_KEYS = st.sampled_from(["a", "b", "0", "1", "10", "01", "-1", "4294967294", "4294967295"])
_TEXT = st.text(st.characters(codec="utf-8", exclude_categories=("Cs",)), max_size=3)
_VALUES = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(-(2**53), 2**53)
    | st.floats(allow_nan=False, allow_infinity=False)
    | _TEXT,
    lambda children: (
        st.lists(children, max_size=3) | st.dictionaries(_KEYS | _TEXT, children, max_size=4)
    ),
    max_leaves=10,
)


def _through_an_app(value: Any) -> Any:
    return cdk.App(context={"value": value}).node.try_get_context("value")


def _ordered(value: Any) -> str:
    """``value`` as JSON with key order kept, so the comparison sees order and int/float."""
    return json.dumps(value, ensure_ascii=False)


@settings(max_examples=150, deadline=None)
@given(value=_VALUES)
def test_as_app_context_value_reads_like_the_app(value: Any) -> None:
    assert _ordered(as_app_context_value(value)) == _ordered(_through_an_app(value))


@pytest.mark.parametrize(
    "value",
    [
        {"kept": 1, "dropped": None, "nested": {"dropped": None}},
        [None, {"dropped": None}, 1.0],
        80.0,
        -0.0,
        0.5,
        1e20,
        1e21,
        # Above 2**53: the exact value and the digits JavaScript prints differ.
        2.0**67 + 2.0**15,
        {"b": 1, "10": 2, "a": 3, "2": 4, "02": 5},
    ],
)
def test_as_app_context_value_examples(value: Any) -> None:
    assert _ordered(as_app_context_value(value)) == _ordered(_through_an_app(value))


def test_the_mapping_is_read_once_and_each_answer_is_a_copy() -> None:
    """Like an App's context: later edits to the mapping, or to an answer, are not seen."""
    context = copy.deepcopy(SHIPPED_CONTEXT)
    loader = ConfigLoader.from_context(context)
    context["project_name"] = "changed"
    loader.get_tags()["Changed"] = "yes"
    assert loader.get_project_name() == SHIPPED_CONTEXT.get("project_name", "gco")
    assert "Changed" not in loader.get_tags()
