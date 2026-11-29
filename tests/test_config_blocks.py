"""The deep merge the cdk.json block readers share (`gco/config_blocks.py`), checked against the copies it replaced.

``deep_merge`` replaced seven private copies: the config loader's, those of the
``eks_capabilities``, ``helm.argocd``, ``hyperpod``, ``pcs`` and ``helm.slurm``
validators, and the PCS preflight's, which the HyperPod preflight imported.
They followed two rules for ``None``, which each caller now names with
``none_keeps_mapping``. The copies are kept below as they were, and Hypothesis
checks the shared function against each over random JSON-shaped blocks. Table
tests then pin, through each caller's public function, the rule that caller
uses. The Helm installer Lambda keeps its own ``deep_merge`` (its image has no
``gco`` package); it is held to the same results here.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator, Mapping
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from cli.hyperpod_preflight import raw_hyperpod_config
from cli.pcs_preflight import raw_pcs_config
from gco.argocd_config import validate_argocd_config
from gco.config.config_loader import ConfigLoader, apply_analytics_environment_overrides
from gco.config_blocks import deep_merge
from gco.eks_capabilities_config import (
    merge_eks_capabilities_overrides,
    normalize_eks_capabilities_config,
)
from gco.hyperpod_config import apply_hyperpod_overrides, validate_hyperpod_config
from gco.pcs_config import apply_pcs_overrides, validate_pcs_config
from gco.slurm_config import validate_slurm_config
from tests._config_fakes import ContextApp
from tests._lambda_imports import load_lambda_module

helm_handler = load_lambda_module("helm-installer")

# ---------------------------------------------------------------------------
# The copies deep_merge replaced, as they were
# ---------------------------------------------------------------------------


def _loader_copy(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """``gco/config/config_loader.py`` and ``gco/eks_capabilities_config.py``."""
    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in overlay.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _loader_copy(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _validator_copy(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """``gco/argocd_config.py``, ``gco/hyperpod_config.py``, ``gco/pcs_config.py`` and ``gco/slurm_config.py``."""
    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in overlay.items():
        if value is None and isinstance(merged.get(key), Mapping):
            continue
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _validator_copy(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _preflight_copy(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """``cli/pcs_preflight.py`` (``cli/hyperpod_preflight.py`` imported it)."""
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _preflight_copy(merged[key], value)
        else:
            merged[key] = value
    return merged


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------

#: Few key names, so the two sides of a merge share keys most of the time.
_KEYS = st.sampled_from(["a", "b", "enabled", "managed", "queue"])
_SCALARS = st.none() | st.booleans() | st.integers(-3, 3) | st.floats(-2, 2) | st.text(max_size=3)
_VALUES = st.recursive(
    _SCALARS,
    lambda children: st.lists(children, max_size=3) | st.dictionaries(_KEYS, children, max_size=4),
    max_leaves=12,
)
_BLOCKS = st.dictionaries(_KEYS, _VALUES, max_size=5)


def _containers(value: object) -> Iterator[object]:
    """Every dict and list inside ``value``, ``value`` included."""
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _containers(item)
    elif isinstance(value, list):
        yield value
        for item in value:
            yield from _containers(item)


@settings(max_examples=300, deadline=None)
@given(base=_BLOCKS, overlay=_BLOCKS)
def test_none_replaces_gives_what_the_loader_and_preflight_copies_gave(
    base: dict[str, Any], overlay: dict[str, Any]
) -> None:
    merged = deep_merge(base, overlay, none_keeps_mapping=False)
    assert merged == _loader_copy(base, overlay)
    assert merged == _preflight_copy(base, overlay)
    assert merged == helm_handler.deep_merge(base, overlay)


@settings(max_examples=300, deadline=None)
@given(base=_BLOCKS, overlay=_BLOCKS)
def test_none_keeps_mapping_gives_what_the_validator_copies_gave(
    base: dict[str, Any], overlay: dict[str, Any]
) -> None:
    assert deep_merge(base, overlay, none_keeps_mapping=True) == _validator_copy(base, overlay)


@settings(max_examples=200, deadline=None)
@given(base=_BLOCKS, overlay=_BLOCKS, none_keeps_mapping=st.booleans())
def test_the_inputs_are_left_alone_and_share_nothing_with_the_result(
    base: dict[str, Any], overlay: dict[str, Any], none_keeps_mapping: bool
) -> None:
    before = (copy.deepcopy(base), copy.deepcopy(overlay))
    merged = deep_merge(base, overlay, none_keeps_mapping=none_keeps_mapping)
    assert (base, overlay) == before
    inputs = {id(item) for item in (*_containers(base), *_containers(overlay))}
    assert not inputs & {id(item) for item in _containers(merged)}


@pytest.mark.parametrize(
    ("overlay", "none_keeps_mapping", "expected"),
    [
        # A nested mapping merges key by key; a list or scalar replaces.
        ({"m": {"y": 3}}, False, {"m": {"x": 1, "y": 3}, "l": [1], "s": "a"}),
        ({"l": [2], "s": 5}, False, {"m": {"x": 1, "y": 2}, "l": [2], "s": 5}),
        # A mapping over a scalar replaces it; a scalar over a mapping too.
        ({"s": {"k": 1}, "m": 0}, False, {"m": 0, "l": [1], "s": {"k": 1}}),
        # None over a mapping: replaced, or kept.
        ({"m": None}, False, {"m": None, "l": [1], "s": "a"}),
        ({"m": None}, True, {"m": {"x": 1, "y": 2}, "l": [1], "s": "a"}),
        # None over anything else replaces under either rule.
        ({"s": None, "l": None}, True, {"m": {"x": 1, "y": 2}, "l": None, "s": None}),
        ({"new": None}, True, {"m": {"x": 1, "y": 2}, "l": [1], "s": "a", "new": None}),
        # The rule applies at every depth.
        ({"m": {"x": None}}, True, {"m": {"x": None, "y": 2}, "l": [1], "s": "a"}),
    ],
)
def test_merge_table(overlay: dict[str, Any], none_keeps_mapping: bool, expected: Any) -> None:
    base = {"m": {"x": 1, "y": 2}, "l": [1], "s": "a"}
    assert deep_merge(base, overlay, none_keeps_mapping=none_keeps_mapping) == expected


def test_none_keeps_a_nested_mapping_at_depth() -> None:
    base = {"outer": {"inner": {"kept": True}}}
    assert deep_merge(base, {"outer": {"inner": None}}, none_keeps_mapping=True) == base
    assert deep_merge(base, {"outer": {"inner": None}}, none_keeps_mapping=False) == {
        "outer": {"inner": None}
    }


# ---------------------------------------------------------------------------
# The rule each caller uses, through its public function
# ---------------------------------------------------------------------------


def _loader_on(context: dict[str, Any]) -> ConfigLoader:
    """A loader that reads ``context`` without validating it (only one reader runs)."""
    loader = ConfigLoader.__new__(ConfigLoader)
    loader.app = ContextApp(context)
    return loader


class TestNoneReplacesCallers:
    """Run-scoped overrides and per-Region overlays in the loader, eks_capabilities, the preflights."""

    def test_analytics_environment_overrides(self) -> None:
        merged = apply_analytics_environment_overrides(
            {"enabled": True, "cognito": {"domain_prefix": "team"}}, {"cognito": None}
        )
        assert merged == {"enabled": True, "cognito": None}

    def test_the_loaders_pcs_region_overlay(self) -> None:
        loader = _loader_on(
            {
                "pcs": {"enabled": True, "managed": {"cluster_name": "shared"}},
                "pcs_regions": {"us-east-1": {"managed": None}},
            }
        )
        assert loader._raw_pcs_config("us-east-1") == {"enabled": True, "managed": None}

    def test_the_loaders_hyperpod_region_overlay(self) -> None:
        loader = _loader_on(
            {
                "hyperpod": {"enabled": True, "queue": {"max_cpu": "8"}},
                "hyperpod_regions": {"us-east-1": {"queue": None}},
            }
        )
        assert loader._raw_hyperpod_config("us-east-1") == {"enabled": True, "queue": None}

    def test_eks_capabilities_overrides_and_defaults(self) -> None:
        assert merge_eks_capabilities_overrides({"ack": {"enabled": True}}, {"ack": None}) == {
            "ack": None
        }
        assert normalize_eks_capabilities_config({"kro": None})["kro"] is None

    def test_the_pcs_preflight_region_overlay(self) -> None:
        context = {
            "pcs": {"enabled": True, "managed": {"cluster_name": "shared"}},
            "pcs_regions": {"us-east-1": {"managed": None}},
        }
        assert raw_pcs_config(context, "us-east-1") == {"enabled": True, "managed": None}
        assert context["pcs"] == {"enabled": True, "managed": {"cluster_name": "shared"}}

    def test_the_hyperpod_preflight_region_overlay(self) -> None:
        context = {
            "hyperpod": {"enabled": True, "queue": {"max_cpu": "8"}},
            "hyperpod_regions": {"us-east-1": {"queue": None}},
        }
        assert raw_hyperpod_config(context, "us-east-1") == {"enabled": True, "queue": None}

    def test_the_helm_installer_keeps_its_own_shallow_merge(self) -> None:
        base = {"chart": {"replicas": 1}, "shared": {"untouched": True}}
        merged = helm_handler.deep_merge(base, {"chart": None})
        assert merged == {"chart": None, "shared": {"untouched": True}}
        # Copies only the top level: values it did not merge are shared.
        assert merged["shared"] is base["shared"]


class TestNoneKeepsMappingCallers:
    """Blocks merged over their defaults, and the pcs / hyperpod run-scoped overrides.

    A ``null`` sub-block reads as an absent one; under the other rule each of
    these validators would reject it as "must be an object".
    """

    def test_argocd(self) -> None:
        assert validate_argocd_config({"gitops": None}) == validate_argocd_config({})

    def test_hyperpod(self) -> None:
        assert validate_hyperpod_config({"queue": None}) == validate_hyperpod_config({})
        assert apply_hyperpod_overrides({"queue": {"max_cpu": "8"}}, {"queue": None}) == {
            "queue": {"max_cpu": "8"}
        }

    def test_pcs(self) -> None:
        assert validate_pcs_config({"identity": None}) == validate_pcs_config({})
        assert apply_pcs_overrides({"managed": {"cluster_name": "a"}}, {"managed": None}) == {
            "managed": {"cluster_name": "a"}
        }

    def test_slurm(self) -> None:
        assert validate_slurm_config({"controller": None}) == validate_slurm_config({})
