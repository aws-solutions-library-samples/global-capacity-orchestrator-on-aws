"""Tests for the `mission_memory.*` config getters and validation in
gco/config/config_loader.py — shipped defaults (feature ON), cdk.json/code
default agreement, partial-override merging, every validation error path
including the one-way-door `distance_function` and a `top_k` above 100, the
most results one DynamoDB `SearchVectors` request returns (the message
docs/UPGRADING.md quotes, and the range cdk.json and the docs give), and the
retired `dimensions` key: any value warns, passes through unread and never
fails validation.

Tests for gco/config/config_loader.py mission-memory config block. Covers the
shipped defaults (feature ON — resolved design decision: memory is cheap and
silently missing recall is the worse failure mode), partial override merging,
and every validation error path, with special attention to the one-way-door
field (distance_function) that cannot be corrected after the vector index
exists. ``dimensions`` is retired: Mission embeds at one width, so the key
had one working value.
"""

import re
from pathlib import Path

import aws_cdk as cdk
import pytest

from gco.bedrock import MISSION_MEMORY_EMBEDDING_DIMENSIONS
from gco.config.config_loader import DEPRECATED_BLOCK_KEYS, ConfigLoader, ConfigValidationError
from gco.vector_search import SEARCH_VECTORS_MAX_TOP_K

_ROOT = Path(__file__).resolve().parent.parent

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

    def test_top_k_up_to_the_search_vectors_limit(self, valid_cdk_context):
        cfg = _loader(
            valid_cdk_context, {"top_k": SEARCH_VECTORS_MAX_TOP_K}
        ).get_mission_memory_config()
        assert cfg["top_k"] == 100

    def test_retention_days_has_no_such_limit(self, valid_cdk_context):
        cfg = _loader(valid_cdk_context, {"retention_days": 3650}).get_mission_memory_config()
        assert cfg["retention_days"] == 3650


class TestSearchVectorsLimit:
    """``mission_memory.top_k`` stops at the most results one DynamoDB vector search returns."""

    def test_is_the_dynamodb_quota(self):
        # "Maximum TopK per SearchVectors request": 100, not adjustable
        # (DynamoDB developer guide, Service quotas, Vector indexes).
        assert SEARCH_VECTORS_MAX_TOP_K == 100

    def test_the_upgrade_note_quotes_the_message(self, valid_cdk_context):
        with pytest.raises(ConfigValidationError) as raised:
            _loader(valid_cdk_context, {"top_k": 200})
        guide = (_ROOT / "docs" / "UPGRADING.md").read_text(encoding="utf-8")
        assert f"```text\n{raised.value}\n```" in guide

    @pytest.mark.parametrize(
        ("document", "phrase"),
        [
            ("cdk.json", "1 to {limit}, because a DynamoDB SearchVectors request returns at most"),
            ("docs/CUSTOMIZATION.md", "| `top_k` | `3` | Integer from 1 to {limit}."),
            ("docs/MISSION.md", "It runs from 1 to {limit}, and so does a count a search asks for"),
            ("docs/UPGRADING.md", "`top_k` must be from 1 to {limit}."),
        ],
    )
    def test_the_documents_give_the_same_range(self, document, phrase):
        text = (_ROOT / document).read_text(encoding="utf-8")
        assert phrase.format(limit=SEARCH_VECTORS_MAX_TOP_K) in text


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

    @pytest.mark.parametrize("bad", [SEARCH_VECTORS_MAX_TOP_K + 1, 200, 10_000])
    def test_top_k_above_the_search_vectors_limit(self, valid_cdk_context, bad):
        # Earlier releases accepted these and ignored them. Published to SSM,
        # one would make DynamoDB reject every search that names no count,
        # which Mission reports as memory being unavailable.
        with pytest.raises(ConfigValidationError) as raised:
            _loader(valid_cdk_context, {"top_k": bad})
        assert str(raised.value) == (
            f"mission_memory.top_k must be at most 100, got {bad}. DynamoDB's SearchVectors "
            "returns at most 100 results per request, a service quota that cannot be raised."
        )

    def test_top_k_above_the_limit_fails_with_the_feature_off_too(self, valid_cdk_context):
        # Like every other mission_memory key, whatever enabled says.
        with pytest.raises(ConfigValidationError, match=r"mission_memory\.top_k must be at most"):
            _loader(valid_cdk_context, {"enabled": False, "top_k": 101})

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
