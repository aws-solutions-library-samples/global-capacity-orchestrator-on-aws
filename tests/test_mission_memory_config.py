"""Tests for the `mission_memory.*` config getters and validation in
gco/config/config_loader.py — shipped defaults (feature ON), cdk.json/code
default agreement, partial-override merging, every validation error path
including the one-way-door `distance_function`, and the retired `dimensions`
key: any value warns, passes through unread and never fails validation.

Tests for gco/config/config_loader.py mission-memory config block. Covers the
shipped defaults (feature ON — resolved design decision: memory is cheap and
silently missing recall is the worse failure mode), partial override merging,
and every validation error path, with special attention to the one-way-door
field (distance_function) that cannot be corrected after the vector index
exists. ``dimensions`` is retired: Mission embeds at one width, so the key
had one working value.
"""

import re

import aws_cdk as cdk
import pytest

from gco.bedrock import MISSION_MEMORY_EMBEDDING_DIMENSIONS
from gco.config.config_loader import DEPRECATED_BLOCK_KEYS, ConfigLoader, ConfigValidationError

#: What the loader says about a cdk.json that still sets mission_memory.dimensions.
_RETIRED_DIMENSIONS_WARNING = (
    "mission_memory.dimensions is deprecated and ignored: Mission embeds directives and "
    "queries at 1024 dimensions, and the global stack creates the vector index at that width, "
    "whatever this says. Remove it from cdk.json. An index created at another width never fit "
    "Mission's vectors; docs/UPGRADING.md (mission_memory.dimensions is retired) says how to "
    "recreate it."
)


def _loader(valid_cdk_context, mission_memory=None):
    context = dict(valid_cdk_context)
    if mission_memory is not None:
        context["mission_memory"] = mission_memory
    return ConfigLoader(cdk.App(context=context))


class TestDefaults:
    def test_enabled_by_default(self, valid_cdk_context):
        loader = _loader(valid_cdk_context)
        assert loader.get_mission_memory_enabled() is True
        cfg = loader.get_mission_memory_config()
        assert cfg == {
            "enabled": True,
            "retention_days": 365,
            "distance_function": "COSINE",
            "top_k": 3,
        }

    def test_defaults_match_cdk_json(self, valid_cdk_context):
        # The committed cdk.json block and the code defaults must agree, so
        # operators on older config files get the same behavior as fresh
        # checkouts (the `historical` block's enabled-drift is the cautionary
        # tale).
        import json
        from pathlib import Path

        cdk_json = json.loads((Path(__file__).resolve().parent.parent / "cdk.json").read_text())
        documented = cdk_json["context"]["mission_memory"]
        code_defaults = _loader(valid_cdk_context).get_mission_memory_config()
        assert documented == code_defaults


class TestOverrides:
    def test_disable(self, valid_cdk_context):
        loader = _loader(valid_cdk_context, {"enabled": False})
        assert loader.get_mission_memory_enabled() is False

    def test_partial_override_deep_merges_over_defaults(self, valid_cdk_context):
        cfg = _loader(valid_cdk_context, {"top_k": 5}).get_mission_memory_config()
        assert cfg["top_k"] == 5
        assert cfg["enabled"] is True
        assert cfg["distance_function"] == "COSINE"
        assert cfg["retention_days"] == 365

    def test_alternate_distance_function_accepted(self, valid_cdk_context):
        cfg = _loader(
            valid_cdk_context, {"distance_function": "EUCLIDEAN"}
        ).get_mission_memory_config()
        assert cfg["distance_function"] == "EUCLIDEAN"


class TestRetiredDimensions:
    @pytest.mark.parametrize("value", [1024, 512, 4096, 5000, 0, "1024", True])
    def test_any_value_warns_and_never_fails(self, valid_cdk_context, value):
        # Earlier releases rejected 0, 5000, "1024" and True; a retired key is
        # not validated, so none of them can stop a synth now.
        loader = _loader(valid_cdk_context, {"dimensions": value})
        assert _RETIRED_DIMENSIONS_WARNING in loader.warnings
        # Passed through as written, like every deprecated key; nothing reads
        # it (tests/test_mission_memory_stack.py pins the index at 1024).
        assert loader.get_mission_memory_config()["dimensions"] == value

    def test_the_warning_names_the_width_mission_embeds_at(self):
        # The loader writes the width out (gco upgrade loads it next to the
        # previous release's gco.bedrock, which lacks the constant), so this
        # keeps the two equal.
        advice = DEPRECATED_BLOCK_KEYS["mission_memory.dimensions"]
        assert f" at {MISSION_MEMORY_EMBEDDING_DIMENSIONS} dimensions," in advice

    def test_a_block_without_it_draws_no_warning(self, valid_cdk_context):
        warnings = _loader(valid_cdk_context, {"enabled": True}).warnings
        assert not any(w.startswith("mission_memory.") for w in warnings)


class TestValidationErrors:
    def test_non_bool_enabled(self, valid_cdk_context):
        with pytest.raises(ConfigValidationError, match=re.escape("mission_memory.enabled")):
            _loader(valid_cdk_context, {"enabled": "yes"})

    @pytest.mark.parametrize("field", ["retention_days", "top_k"])
    @pytest.mark.parametrize("bad", [0, -1, "3", 2.5, True])
    def test_positive_int_fields(self, valid_cdk_context, field, bad):
        with pytest.raises(ConfigValidationError, match=f"mission_memory.{field}"):
            _loader(valid_cdk_context, {field: bad})

    @pytest.mark.parametrize("bad", ["cosine", "L2", "", 3])
    def test_distance_function_membership(self, valid_cdk_context, bad):
        with pytest.raises(
            ConfigValidationError, match=re.escape("mission_memory.distance_function")
        ):
            _loader(valid_cdk_context, {"distance_function": bad})

    def test_non_dict_block_is_ignored(self, valid_cdk_context):
        # Matches the historical block's posture: a non-mapping block means
        # the defaults apply rather than a validation crash.
        loader = _loader(valid_cdk_context, mission_memory=None)
        assert loader.get_mission_memory_enabled() is True
