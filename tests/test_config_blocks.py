"""The deep merge and shape checks the cdk.json block readers share (`gco/config_blocks.py`), checked against the copies they replaced.

``deep_merge`` replaced seven private copies: the config loader's, those of the
``eks_capabilities``, ``helm.argocd``, ``hyperpod``, ``pcs`` and ``helm.slurm``
validators, and the PCS preflight's, which the HyperPod preflight imported.
They followed two rules for ``None``, which each caller now names with
``none_keeps_mapping``. The copies are kept below as they were, and Hypothesis
checks the shared function against each over random JSON-shaped blocks. Table
tests then pin, through each caller's public function, the rule that caller
uses. The Helm installer Lambda keeps its own ``deep_merge`` (its image has no
``gco`` package); it is held to the same results here.

``BlockChecks`` replaced the shape checks that the ``helm.argocd``,
``eks_capabilities``, ``hyperpod``, ``pcs`` and ``helm.slurm`` validators had
copied with the same messages: ``_reject_unknown_keys``, ``_require_object``,
``_require_bool``, ``_require_int``, ``_require_choice`` and
``_require_nonempty_string``. Each module binds the shared checks to those
names with its own error type; Hypothesis checks every binding against the
copy it replaced (same return value, or the same exception type and message).
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Iterator, Mapping
from types import ModuleType
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from cli.hyperpod_preflight import raw_hyperpod_config
from cli.pcs_preflight import raw_pcs_config
from gco import argocd_config, eks_capabilities_config, hyperpod_config, pcs_config, slurm_config
from gco.argocd_config import validate_argocd_config
from gco.config.config_loader import ConfigLoader, apply_analytics_environment_overrides
from gco.config_blocks import BlockChecks, deep_merge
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


# ---------------------------------------------------------------------------
# BlockChecks: the shape checks five validators had copied
# ---------------------------------------------------------------------------


def _reject_unknown_keys_copy(error: type[Exception]) -> Callable[..., None]:
    """``_reject_unknown_keys`` of hyperpod_config, pcs_config and slurm_config."""

    def check(block: Mapping[str, Any], allowed: Iterable[str], path: str) -> None:
        allowed_set = set(allowed)
        unknown = sorted(str(key) for key in block if key not in allowed_set)
        if unknown:
            raise error(
                f"{path} contains unknown key(s): {', '.join(unknown)}; "
                f"allowed keys: {', '.join(sorted(allowed_set))}"
            )

    return check


def _reject_unknown_keys_sorted_copy(error: type[Exception]) -> Callable[..., None]:
    """``_reject_unknown_keys`` of argocd_config and eks_capabilities_config.

    It sorts ``allowed`` itself rather than a set of it, which reads the same
    for every caller: each passes keys or a tuple without a repeated name.
    """

    def check(block: Mapping[str, Any], allowed: Any, path: str) -> None:
        unknown = sorted(str(key) for key in block if key not in set(allowed))
        if unknown:
            raise error(
                f"{path} contains unknown key(s): {', '.join(unknown)}; "
                f"allowed keys: {', '.join(sorted(allowed))}"
            )

    return check


def _require_object_copy(error: type[Exception]) -> Callable[..., Mapping[str, Any]]:
    def check(value: object, path: str) -> Mapping[str, Any]:
        if not isinstance(value, Mapping):
            raise error(f"{path} must be an object, got {value!r}")
        return value

    return check


def _require_bool_copy(error: type[Exception]) -> Callable[..., bool]:
    def check(value: object, path: str) -> bool:
        if type(value) is not bool:
            raise error(f"{path} must be a boolean, got {value!r}")
        return value

    return check


def _require_int_copy(error: type[Exception]) -> Callable[..., int]:
    def check(value: object, bounds: tuple[int, int], path: str) -> int:
        low, high = bounds
        if type(value) is not int or not low <= value <= high:
            raise error(f"{path} must be an integer between {low} and {high}, got {value!r}")
        return value

    return check


def _require_choice_copy(error: type[Exception]) -> Callable[..., str]:
    def check(value: object, choices: Iterable[str], path: str) -> str:
        options = tuple(choices)
        if not isinstance(value, str) or value not in options:
            raise error(f"{path} must be one of {', '.join(options)}, got {value!r}")
        return value

    return check


def _require_nonempty_string_copy(error: type[Exception]) -> Callable[..., str]:
    def check(value: object, path: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise error(f"{path} must be a non-empty string, got {value!r}")
        return value.strip()

    return check


_ANY = (
    st.none()
    | st.booleans()
    | st.integers(-20, 20)
    | st.floats(allow_nan=False)
    | st.text(max_size=4)
    | st.lists(st.integers(), max_size=2)
    | st.dictionaries(st.text(max_size=2), st.integers(), max_size=2)
)
_PATH = st.sampled_from(["pcs.managed.size", "hyperpod.queue", "helm.slurm.partitions.cpu"])
_NAMES = st.sampled_from(["a", "b", "enabled", "mode", "_comment"])
_ARGUMENTS: dict[str, st.SearchStrategy[tuple[Any, ...]]] = {
    "_reject_unknown_keys": st.tuples(
        st.dictionaries(_NAMES | st.integers(0, 2), _ANY, max_size=4),
        st.frozensets(_NAMES) | st.lists(_NAMES, unique=True).map(tuple),
        _PATH,
    ),
    "_require_object": st.tuples(_ANY, _PATH),
    "_require_bool": st.tuples(_ANY, _PATH),
    "_require_int": st.tuples(
        _ANY | st.integers(-5, 5), st.tuples(st.integers(-5, 5), st.integers(-5, 5)), _PATH
    ),
    "_require_choice": st.tuples(
        _ANY | _NAMES, st.lists(_NAMES, unique=True, max_size=4).map(tuple), _PATH
    ),
    "_require_nonempty_string": st.tuples(_ANY | st.sampled_from(["", " ", " x ", "y"]), _PATH),
}

#: Each module's bound check and the copy it replaced. ``eks_capabilities``'
#: ``_require_bool`` returned ``None``; its callers never read the result.
_BOUND_CHECKS = [
    (argocd_config, "_reject_unknown_keys", _reject_unknown_keys_sorted_copy),
    (argocd_config, "_require_int", _require_int_copy),
    (eks_capabilities_config, "_reject_unknown_keys", _reject_unknown_keys_sorted_copy),
    (eks_capabilities_config, "_require_bool", _require_bool_copy),
    *(
        (module, helper, copy_of)
        for module in (hyperpod_config, pcs_config, slurm_config)
        for helper, copy_of in (
            ("_reject_unknown_keys", _reject_unknown_keys_copy),
            ("_require_object", _require_object_copy),
            ("_require_bool", _require_bool_copy),
            ("_require_int", _require_int_copy),
        )
    ),
    (hyperpod_config, "_require_choice", _require_choice_copy),
    (pcs_config, "_require_choice", _require_choice_copy),
    (pcs_config, "_require_nonempty_string", _require_nonempty_string_copy),
    (slurm_config, "_require_nonempty_string", _require_nonempty_string_copy),
]

_ERRORS = {
    argocd_config: argocd_config.ArgoCdConfigError,
    eks_capabilities_config: eks_capabilities_config.EksCapabilitiesConfigError,
    hyperpod_config: hyperpod_config.HyperpodConfigError,
    pcs_config: pcs_config.PcsConfigError,
    slurm_config: slurm_config.SlurmConfigError,
}


def _outcome(check: Callable[..., Any], arguments: tuple[Any, ...]) -> tuple[Any, ...]:
    try:
        return ("returned", check(*arguments))
    except Exception as exc:
        return ("raised", type(exc), str(exc))


@pytest.mark.parametrize(
    ("module", "helper", "copy_of"),
    _BOUND_CHECKS,
    ids=[f"{module.__name__.rpartition('.')[2]}.{helper}" for module, helper, _ in _BOUND_CHECKS],
)
@settings(max_examples=150, deadline=None)
@given(data=st.data())
def test_each_bound_check_behaves_like_the_copy_it_replaced(
    module: ModuleType, helper: str, copy_of: Callable[..., Any], data: st.DataObject
) -> None:
    arguments = data.draw(_ARGUMENTS[helper])
    shared = _outcome(getattr(module, helper), arguments)
    expected = _outcome(copy_of(_ERRORS[module]), arguments)
    assert shared == expected


def test_the_checks_raise_the_error_type_they_were_built_with() -> None:
    class BlockError(ValueError):
        pass

    checks = BlockChecks(BlockError)
    with pytest.raises(BlockError, match=r"^p must be a boolean, got 'true'$"):
        checks.require_bool("true", "p")
    with pytest.raises(BlockError, match=r"^p must be an integer between 0 and 5, got True$"):
        checks.require_int(True, (0, 5), "p")
    with pytest.raises(BlockError, match=r"^p must be one of b, a, got 'c'$"):
        checks.require_choice("c", ("b", "a"), "p")
    with pytest.raises(BlockError, match=r"^p must be an object, got \[\]$"):
        checks.require_object([], "p")
    with pytest.raises(BlockError, match=r"^p must be a non-empty string, got ' '$"):
        checks.require_nonempty_string(" ", "p")
    with pytest.raises(
        BlockError, match=r"^blk contains unknown key\(s\): 1, z; allowed keys: a, b$"
    ):
        checks.reject_unknown_keys({"z": 1, 1: 2, "a": 3}, ("b", "a"), "blk")


def test_the_checks_return_what_they_accept() -> None:
    checks = BlockChecks(ValueError)
    assert checks.require_bool(False, "p") is False
    assert checks.require_int(5, (0, 5), "p") == 5
    assert checks.require_choice("a", ("b", "a"), "p") == "a"
    assert checks.require_object({"k": 1}, "p") == {"k": 1}
    assert checks.require_nonempty_string(" x ", "p") == "x"
    assert checks.reject_unknown_keys({"a": 1}, {"a"}, "blk") is None
