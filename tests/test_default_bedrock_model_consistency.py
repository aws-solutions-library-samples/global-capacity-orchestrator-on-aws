"""Every checked-in Bedrock model default has one source in ``cdk.json``.
Guards the exact `cdk.json` `context.bedrock` mapping for Mission, capacity
advisor, Claude Code, Codex (`global.openai.gpt-6.2-sol` plus independent
`xhigh`), OpenCode (`global.moonshotai.kimi-k3`), embeddings, and
`generation_reasoning`. Verifies each accessor's isolated failure domain and
strict whitespace/type/effort validation, canonical package-data resolution,
default-only Converse reasoning, the provider-specific sampling normalization
(GPT, Grok, and Kimi K3 dropping `temperature`; Kimi K2.5 keeping it because
the Moonshot rule is an enumerated allowlist; Ergo 1.0 dropping `temperature`,
`topP` and `stopSequences` while Nova keeps them), the complete Mission scaffold
replay fixtures for every session default, retirement of the pre-v6 shared
model API, and fail-closed migration guidance from legacy `thinking` to
`generation_reasoning` even when both keys appear.

Four independent interactive/generation model keys live under
``context.bedrock``: Mission sampling, the capacity advisor, Claude Code, and
Codex. Each consumer resolves its own key through :mod:`gco.bedrock`; Converse
reasoning, Claude configuration, and Codex Responses-API reasoning stay in
separate validation domains. The retired pre-v6 ``default_model_id`` and
``thinking`` keys fail closed with explicit rename guidance. The dependency
scanner reads the JSON paths directly, and the configured Mission and Codex
models must each have a complete captured scaffolder fixture.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

import gco.bedrock as bedrock_config
import gco_mcp.mission.sampling as mission_sampling
from cli.capacity.advisor import BedrockCapacityAdvisor
from gco.bedrock import (
    INFERENCE_PROFILE_GEO_PREFIX_RE,
    INFERENCE_PROFILE_GEOGRAPHIES,
    build_bedrock_converse_options,
    get_default_bedrock_configuration,
    get_default_bedrock_thinking_effort,
    get_default_capacity_advisor_model_id,
    get_default_claude_code_model_id,
    get_default_codex_configuration,
    get_default_codex_model_id,
    get_default_codex_reasoning_effort,
    get_default_mission_model_id,
    get_default_opencode_model_id,
)
from gco_mcp.mission.sampling import BedrockSamplingBackend
from tests._scaffold_replay import (
    CANONICAL_CAPTURE_SLUGS,
    DEFAULT_FIXTURE,
    DEFAULT_FIXTURE_PATH,
    DEFAULT_MODEL_ID,
    FIXTURES_BY_MODEL,
    model_fixture_slug,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Pin the intended defaults independently from the loader so accidental model
# or reasoning changes are visible in review and CI. Every consumer moves its
# own key; equality between today's three Anthropic defaults is incidental.
_EXPECTED_MISSION_MODEL_ID = "global.anthropic.claude-opus-5-5"
_EXPECTED_CAPACITY_ADVISOR_MODEL_ID = "global.anthropic.claude-opus-5-5"
_EXPECTED_CLAUDE_CODE_MODEL_ID = "global.anthropic.claude-opus-5-5"
_EXPECTED_CODEX_MODEL_ID = "global.openai.gpt-6.2-sol"
_EXPECTED_CODEX = {"reasoning_effort": "xhigh"}
_EXPECTED_OPENCODE_MODEL_ID = "global.moonshotai.kimi-k3"
_EXPECTED_EMBEDDING_MODEL_ID = "amazon.titan-embed-text-v2:0"
_EXPECTED_FIXTURE_NAME = "global_anthropic_claude_opus_5_5.json"
_EXPECTED_CODEX_FIXTURE_NAME = "global_openai_gpt_6_2_sol.json"
_EXPECTED_OPENCODE_FIXTURE_NAME = "global_moonshotai_kimi_k3.json"
_EXPECTED_GENERATION_REASONING = {"effort": "high"}
_RUNTIME_SOURCE_ROOTS = ("cli", "gco", "gco_mcp", "scripts", ".github/scripts")
_RUNTIME_SOURCE_SUFFIXES = {".py", ".sh"}


def test_cdk_json_is_the_single_mission_default_source(monkeypatch: Any) -> None:
    """Mission sampling resolves exactly the Mission cdk.json value."""
    monkeypatch.delenv("GCO_MISSION_BEDROCK_MODEL_ID", raising=False)

    configured = get_default_mission_model_id(PROJECT_ROOT / "cdk.json")
    configuration = get_default_bedrock_configuration(PROJECT_ROOT / "cdk.json")

    assert configured == _EXPECTED_MISSION_MODEL_ID
    assert configuration.mission_model_id == _EXPECTED_MISSION_MODEL_ID
    assert configuration.thinking_effort == _EXPECTED_GENERATION_REASONING["effort"]
    assert get_default_bedrock_thinking_effort(PROJECT_ROOT / "cdk.json") == "high"
    assert BedrockSamplingBackend().model_id == configured
    assert BedrockSamplingBackend.from_canonical_default().model_id == configured


def test_cdk_json_is_the_single_capacity_advisor_default_source() -> None:
    """The capacity advisor resolves exactly its own cdk.json value.

    Asserting the advisor's lazy class attribute against the dedicated pin
    (not against the Mission value) keeps this test honest when the two
    generation keys eventually diverge.
    """
    configured = get_default_capacity_advisor_model_id(PROJECT_ROOT / "cdk.json")
    configuration = get_default_bedrock_configuration(PROJECT_ROOT / "cdk.json")

    assert configured == _EXPECTED_CAPACITY_ADVISOR_MODEL_ID
    assert configuration.capacity_advisor_model_id == _EXPECTED_CAPACITY_ADVISOR_MODEL_ID
    assert configured == BedrockCapacityAdvisor.DEFAULT_MODEL


def test_cdk_json_is_the_single_claude_code_default_source(monkeypatch: Any) -> None:
    """Autopilot's model resolver consumes the Claude Code cdk.json value.

    The Claude Code default is its own knob: asserting the resolver against
    the pin (not against a generation value) keeps this test honest when the
    keys eventually diverge.
    """
    from cli.autopilot import resolve_model

    monkeypatch.delenv("GCO_AUTOPILOT_MODEL", raising=False)

    configured = get_default_claude_code_model_id(PROJECT_ROOT / "cdk.json")
    resolved_model, warnings = resolve_model(None)

    assert configured == _EXPECTED_CLAUDE_CODE_MODEL_ID
    assert resolved_model == configured
    assert warnings == []


def test_cdk_json_is_the_single_codex_default_source(monkeypatch: Any) -> None:
    """Codex model and xhigh effort resolve from their independent mapping."""
    from cli.autopilot import resolve_codex_model, resolve_codex_reasoning_effort

    monkeypatch.delenv("GCO_AUTOPILOT_CODEX_MODEL", raising=False)
    monkeypatch.delenv("GCO_AUTOPILOT_MODEL", raising=False)

    configuration = get_default_codex_configuration(PROJECT_ROOT / "cdk.json")
    resolved_model, warnings = resolve_codex_model(None)

    assert configuration.model_id == _EXPECTED_CODEX_MODEL_ID
    assert configuration.reasoning_effort == _EXPECTED_CODEX["reasoning_effort"]
    assert get_default_codex_model_id(PROJECT_ROOT / "cdk.json") == _EXPECTED_CODEX_MODEL_ID
    assert get_default_codex_reasoning_effort(PROJECT_ROOT / "cdk.json") == "xhigh"
    assert resolved_model == _EXPECTED_CODEX_MODEL_ID
    assert resolve_codex_reasoning_effort() == "xhigh"
    assert warnings == []
    assert "CodexAutopilotConfiguration" in bedrock_config.__all__
    assert "get_default_codex_configuration" in bedrock_config.__all__
    assert "get_default_codex_model_id" in bedrock_config.__all__
    assert "get_default_codex_reasoning_effort" in bedrock_config.__all__


def test_cdk_json_is_the_single_opencode_default_source(monkeypatch: Any) -> None:
    """The OpenCode session model resolves from its own scalar key.

    OpenCode has no engine-owned reasoning knob (Kimi K3 reasons on its
    own), so unlike Codex there is no sibling mapping to validate; the key
    is independent of every other default the same way the Claude Code and
    Codex keys are.
    """
    from cli.autopilot import resolve_opencode_model

    monkeypatch.delenv("GCO_AUTOPILOT_OPENCODE_MODEL", raising=False)
    monkeypatch.delenv("GCO_AUTOPILOT_MODEL", raising=False)

    configured = get_default_opencode_model_id(PROJECT_ROOT / "cdk.json")
    resolved_model, warnings = resolve_opencode_model(None)

    assert configured == _EXPECTED_OPENCODE_MODEL_ID
    assert resolved_model == configured
    assert warnings == []
    assert "get_default_opencode_model_id" in bedrock_config.__all__


def test_the_single_advisory_surface_is_fully_retired() -> None:
    """The pre-v6 one-knob API is gone, not aliased.

    ``DEFAULT_BEDROCK_MODEL_ID`` and ``get_default_bedrock_model_id`` steered
    two features through one value; the split is a breaking change and the
    old names must not quietly keep working.
    """
    assert not hasattr(bedrock_config, "DEFAULT_BEDROCK_MODEL_ID")
    assert not hasattr(bedrock_config, "get_default_bedrock_model_id")
    assert "DEFAULT_BEDROCK_MODEL_ID" not in bedrock_config.__all__
    assert not hasattr(mission_sampling, "DEFAULT_BEDROCK_MODEL_ID")
    assert "DEFAULT_BEDROCK_MODEL_ID" not in mission_sampling.__all__


def test_legacy_default_model_id_key_fails_closed_with_rename_instructions() -> None:
    """An un-migrated config is an error naming both replacement keys.

    The legacy key wins over otherwise-valid new keys: silently ignoring it
    would let a stale value linger in review while the runtime reads
    something else.
    """
    payload = _bedrock_payload()
    payload["context"]["bedrock"]["default_model_id"] = "us.amazon.nova-pro-v1:0"

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config._bedrock_configuration_from_payload(payload, Path("/canonical/cdk.json"))

    message = str(exc_info.value)
    assert "context.bedrock.default_model_id" in message
    assert "mission_default_model_id" in message
    assert "capacity_advisor_default_model_id" in message


def test_fixture_capture_preserves_canonical_reasoning_provenance(monkeypatch: Any) -> None:
    """Canonical capture bypasses model env overrides; other IDs stay explicit."""
    from scripts import capture_scaffold_fixtures as capture

    monkeypatch.setenv("GCO_MISSION_BEDROCK_MODEL_ID", "anthropic.environment-override")

    canonical = capture._backend_for_capture(_EXPECTED_MISSION_MODEL_ID, "us-east-1")
    assert canonical.model_id == _EXPECTED_MISSION_MODEL_ID
    assert canonical._uses_default_model is True

    explicit = capture._backend_for_capture("anthropic.explicit-override", "us-east-1")
    assert explicit.model_id == "anthropic.explicit-override"
    assert explicit._uses_default_model is False


def test_exact_default_literals_are_absent_from_all_runtime_sources() -> None:
    """No runtime module or shell script may recreate any operational pin."""
    pins = {
        _EXPECTED_MISSION_MODEL_ID,
        _EXPECTED_CAPACITY_ADVISOR_MODEL_ID,
        _EXPECTED_CLAUDE_CODE_MODEL_ID,
        _EXPECTED_CODEX_MODEL_ID,
        _EXPECTED_OPENCODE_MODEL_ID,
    }
    violations: list[str] = []
    for root_name in _RUNTIME_SOURCE_ROOTS:
        for path in sorted((PROJECT_ROOT / root_name).rglob("*")):
            if not path.is_file() or path.suffix not in _RUNTIME_SOURCE_SUFFIXES:
                continue
            relative_path = path.relative_to(PROJECT_ROOT).as_posix()
            content = path.read_text(encoding="utf-8")
            if any(pin in content for pin in pins):
                violations.append(relative_path)

    assert violations == []


def test_retired_reasoning_key_is_absent_from_current_facing_sources() -> None:
    """Only migration diagnostics may name the retired configuration path."""
    forbidden = (
        "context.bedrock.thinking",
        "bedrock.thinking",
        "thinking.effort",
        '"thinking": {"effort"',
    )
    allowed_migration_sources = {
        "gco/bedrock.py",
        # The guide's "Two keys are retired" note gives the rename, and
        # tests/test_cdk_json_keys_documented.py requires it to name every key
        # the loader accepts, the retired ones included.
        "docs/CUSTOMIZATION.md",
        "tests/README.md",
        "tests/test_default_bedrock_model_consistency.py",
    }
    violations: list[str] = []
    for root_name in (".github", "cli", "docs", "gco", "gco_mcp", "scripts", "tests"):
        for path in sorted((PROJECT_ROOT / root_name).rglob("*")):
            if not path.is_file() or path.suffix not in {".md", ".py", ".sh"}:
                continue
            relative = path.relative_to(PROJECT_ROOT)
            if any(part.startswith(".") and part != ".github" for part in relative.parts):
                continue
            relative_path = relative.as_posix()
            if relative_path in allowed_migration_sources:
                continue
            content = path.read_text(encoding="utf-8")
            for token in forbidden:
                if token in content:
                    violations.append(f"{relative_path}: {token}")

    assert violations == []


def test_ambient_cdk_json_cannot_override_the_canonical_defaults(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Current-directory configuration is outside the model trust boundary."""
    ambient = tmp_path / "cdk.json"
    ambient.write_text(
        json.dumps(
            {
                "context": {
                    "bedrock": {
                        "mission_default_model_id": "us.amazon.nova-pro-v1:0",
                        "capacity_advisor_default_model_id": "us.amazon.nova-pro-v1:0",
                        "claude_code_default_model_id": "us.amazon.nova-pro-v1:0",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    assert get_default_mission_model_id() == _EXPECTED_MISSION_MODEL_ID
    assert get_default_capacity_advisor_model_id() == _EXPECTED_CAPACITY_ADVISOR_MODEL_ID
    assert get_default_claude_code_model_id() == _EXPECTED_CLAUDE_CODE_MODEL_ID


def test_default_cdk_json_is_shipped_for_installed_cli_and_mcp_use() -> None:
    """Clone-free installations retain access to the same canonical file."""
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    data_files = project["tool"]["setuptools"]["data-files"]

    assert "cdk.json" in data_files["share/gco"]


def test_installed_config_uses_distribution_metadata(tmp_path: Path, monkeypatch: Any) -> None:
    """Non-default installation schemes resolve their recorded data path."""
    installed_config = tmp_path / "custom-scheme" / "share" / "gco" / "cdk.json"
    installed_config.parent.mkdir(parents=True)
    installed_config.write_text("{}", encoding="utf-8")
    recorded_path = Path("../../../share/gco/cdk.json")

    class _FakeDistribution:
        files = (recorded_path,)

        @staticmethod
        def locate_file(relative_path: Path) -> Path:
            assert relative_path == recorded_path
            return installed_config

    def _fake_distribution(name: str) -> _FakeDistribution:
        assert name == "gco-cli"
        return _FakeDistribution()

    monkeypatch.setattr(bedrock_config.metadata, "distribution", _fake_distribution)

    assert bedrock_config._installed_cdk_json_path() == installed_config.resolve()


def test_mission_default_has_the_exact_complete_replay_fixture() -> None:
    """The configured Mission default has all canonical live-captured responses."""
    assert DEFAULT_MODEL_ID == _EXPECTED_MISSION_MODEL_ID
    assert DEFAULT_FIXTURE.model_id == _EXPECTED_MISSION_MODEL_ID
    assert DEFAULT_FIXTURE.path == DEFAULT_FIXTURE_PATH
    assert DEFAULT_FIXTURE_PATH.name == _EXPECTED_FIXTURE_NAME
    assert set(CANONICAL_CAPTURE_SLUGS) <= {capture.slug for capture in DEFAULT_FIXTURE.captures}


def test_codex_default_has_the_exact_complete_mission_replay_fixture() -> None:
    """The Codex default remains proved as an explicit Mission override."""
    fixture = FIXTURES_BY_MODEL[_EXPECTED_CODEX_MODEL_ID]
    expected_path = (
        PROJECT_ROOT
        / "tests"
        / "fixtures"
        / "scaffold_responses"
        / f"{model_fixture_slug(_EXPECTED_CODEX_MODEL_ID)}.json"
    )

    assert get_default_codex_model_id(PROJECT_ROOT / "cdk.json") == fixture.model_id
    assert fixture.path == expected_path
    assert fixture.path.name == _EXPECTED_CODEX_FIXTURE_NAME
    assert set(CANONICAL_CAPTURE_SLUGS) <= {capture.slug for capture in fixture.captures}


def test_opencode_default_has_the_exact_complete_mission_replay_fixture() -> None:
    """The OpenCode default is proved as an explicit Mission override too."""
    fixture = FIXTURES_BY_MODEL[_EXPECTED_OPENCODE_MODEL_ID]
    expected_path = (
        PROJECT_ROOT
        / "tests"
        / "fixtures"
        / "scaffold_responses"
        / f"{model_fixture_slug(_EXPECTED_OPENCODE_MODEL_ID)}.json"
    )

    assert get_default_opencode_model_id(PROJECT_ROOT / "cdk.json") == fixture.model_id
    assert fixture.path == expected_path
    assert fixture.path.name == _EXPECTED_OPENCODE_FIXTURE_NAME
    assert set(CANONICAL_CAPTURE_SLUGS) <= {capture.slug for capture in fixture.captures}


@pytest.mark.parametrize(
    "model_id",
    [
        pytest.param(_EXPECTED_MISSION_MODEL_ID, id="mission-default"),
        pytest.param(_EXPECTED_CAPACITY_ADVISOR_MODEL_ID, id="capacity-advisor-default"),
        pytest.param(_EXPECTED_CLAUDE_CODE_MODEL_ID, id="claude-code-default"),
        pytest.param(_EXPECTED_CODEX_MODEL_ID, id="codex-default"),
        pytest.param(_EXPECTED_OPENCODE_MODEL_ID, id="opencode-default"),
    ],
)
def test_default_model_is_a_system_defined_inference_profile_id(model_id: str) -> None:
    """Each default's shape matches the dependency scanner's family comparator.

    A profile id is ``<geography>.<provider>.<model>``. The trailing
    ``-vMAJOR:MINOR`` revision is optional — Anthropic ships newer profiles
    without one (``global.anthropic.claude-opus-5-5``) — but when it is present it
    must carry the ``:MINOR`` half, because the scanner strips exactly that
    form when deriving a model family. The scanner reads every generation
    default, so all must satisfy the comparator's contract (the embedding
    default is a foundation model with its own shape test below).
    """
    assert model_id.startswith(("global.", "us.", "eu.", "apac.", "jp.")), model_id
    geography, _, remainder = model_id.partition(".")
    provider, _, model_name = remainder.partition(".")
    assert geography and provider and model_name, model_id
    if "-v" in model_name:
        assert ":" in model_name.rsplit("-v", 1)[-1], model_id


def test_embedding_default_shape_matches_the_scanner_comparator() -> None:
    """The embedding default stays orderable by the dependency scanner.

    ``embedding_model_id`` is a plain foundation-model id (no geography
    segment — it is not an inference profile), and the scanner's
    ``get_latest_bedrock_embedding_model`` skips ids without a numeric
    version key because they cannot be ranked. When the ``-v`` revision is
    present it must carry the ``:MINOR`` half, matching exactly what the
    family derivation strips, so one Titan embedding line stays one family.
    """
    provider, _, model_name = _EXPECTED_EMBEDDING_MODEL_ID.partition(".")
    assert provider and model_name, _EXPECTED_EMBEDDING_MODEL_ID
    assert "." not in model_name, "embedding default must not be an inference-profile id"
    assert any(char.isdigit() for char in model_name), (
        "the scanner cannot rank a version-less embedding id"
    )
    if "-v" in model_name:
        assert ":" in model_name.rsplit("-v", 1)[-1], _EXPECTED_EMBEDDING_MODEL_ID


def test_cdk_json_contains_exactly_the_managed_default_model_keys() -> None:
    """Each default is one scalar; no unmanaged sibling keys can creep in."""
    payload = json.loads((PROJECT_ROOT / "cdk.json").read_text(encoding="utf-8"))
    bedrock = payload["context"]["bedrock"]

    assert bedrock == {
        "mission_default_model_id": _EXPECTED_MISSION_MODEL_ID,
        "capacity_advisor_default_model_id": _EXPECTED_CAPACITY_ADVISOR_MODEL_ID,
        "claude_code_default_model_id": _EXPECTED_CLAUDE_CODE_MODEL_ID,
        "codex_default_model_id": _EXPECTED_CODEX_MODEL_ID,
        "codex": _EXPECTED_CODEX,
        "opencode_default_model_id": _EXPECTED_OPENCODE_MODEL_ID,
        "embedding_model_id": _EXPECTED_EMBEDDING_MODEL_ID,
        "generation_reasoning": _EXPECTED_GENERATION_REASONING,
    }


def test_embedding_default_resolves_through_the_canonical_accessor() -> None:
    """Mission memory's embedding model comes from the same canonical file,
    with validation independent of the generation keys."""
    from gco.bedrock import get_default_embedding_model_id

    assert get_default_embedding_model_id(PROJECT_ROOT / "cdk.json") == _EXPECTED_EMBEDDING_MODEL_ID


def test_default_high_thinking_translates_to_native_converse_fields() -> None:
    """Claude adaptive thinking carries the effort in its own ``output_config``.

    ``temperature``/``topP`` are dropped (Claude removed sampling controls from
    Opus 4.7 onward and answers a ValidationException for them) while
    ``maxTokens`` — an opt-in cap that GCO's own call sites no longer set —
    still passes through for callers that supply one.
    """
    options = build_bedrock_converse_options(
        _EXPECTED_MISSION_MODEL_ID,
        inference_config={"maxTokens": 2048, "temperature": 0.2, "topP": 0.9},
        cdk_json_path=PROJECT_ROOT / "cdk.json",
    )

    assert options == {
        "inferenceConfig": {"maxTokens": 2048},
        "additionalModelRequestFields": {
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "high"},
        },
    }


def test_openai_gpt_converse_options_drop_unsupported_temperature() -> None:
    """Mission can explicitly use the Codex default through Converse.

    GPT-6 Sol rejects ``temperature`` at the service boundary, while an explicit
    output cap remains a supported caller choice and no Claude/Nova reasoning
    dialect should be attached.
    """
    options = build_bedrock_converse_options(
        _EXPECTED_CODEX_MODEL_ID,
        inference_config={"maxTokens": 2048, "temperature": 0.2},
        apply_default_reasoning=False,
    )

    assert options == {"inferenceConfig": {"maxTokens": 2048}}


def test_xai_grok_converse_options_drop_unsupported_temperature() -> None:
    """Grok rejects temperature while retaining supported generic controls."""
    options = build_bedrock_converse_options(
        "global.xai.grok-4.6",
        inference_config={"maxTokens": 2048, "temperature": 0.2},
        apply_default_reasoning=False,
    )

    assert options == {"inferenceConfig": {"maxTokens": 2048}}


@pytest.mark.parametrize(
    "model_id",
    [
        _EXPECTED_OPENCODE_MODEL_ID,
        "us.moonshotai.kimi-k3",
        "moonshotai.kimi-k3",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/eu.moonshotai.kimi-k3",
    ],
)
def test_kimi_k3_converse_options_drop_unsupported_temperature(model_id: str) -> None:
    """The OpenCode default rejects ``temperature`` ("This model doesn't support
    the temperature field") for canonical and explicit callers alike, so the
    shared builder strips it while keeping the caller's output cap."""
    options = build_bedrock_converse_options(
        model_id,
        inference_config={"maxTokens": 2048, "temperature": 0.2},
        apply_default_reasoning=False,
    )

    assert options == {"inferenceConfig": {"maxTokens": 2048}}


#: The inference-profile scopes the Bedrock User Guide documents ("Regional
#: availability by models": US, CA, EU, APAC, JP, AU, IN, plus Global) and the
#: AWS GovCloud (US) ``us-gov`` scope, pinned independently of the module.
_DOCUMENTED_PROFILE_GEOGRAPHIES = ("global", "us", "us-gov", "ca", "eu", "apac", "jp", "au", "in")


def test_inference_profile_geographies_match_the_documented_set() -> None:
    assert INFERENCE_PROFILE_GEOGRAPHIES == _DOCUMENTED_PROFILE_GEOGRAPHIES


@pytest.mark.parametrize("geography", _DOCUMENTED_PROFILE_GEOGRAPHIES)
def test_every_documented_geography_prefix_is_stripped(geography: str) -> None:
    """Each scope folds onto the model line, so ``in.`` Kimi K3 drops temperature too."""
    assert INFERENCE_PROFILE_GEO_PREFIX_RE.sub("", f"{geography}.moonshotai.kimi-k3") == (
        "moonshotai.kimi-k3"
    )
    options = build_bedrock_converse_options(
        f"{geography}.moonshotai.kimi-k3",
        inference_config={"maxTokens": 2048, "temperature": 0.2},
        apply_default_reasoning=False,
    )

    assert options == {"inferenceConfig": {"maxTokens": 2048}}


@pytest.mark.parametrize("model_id", ["sa.moonshotai.kimi-k3", "india.moonshotai.kimi-k3"])
def test_undocumented_scopes_are_not_stripped(model_id: str) -> None:
    """Only documented scopes fold; anything else stays an unknown model id."""
    assert INFERENCE_PROFILE_GEO_PREFIX_RE.sub("", model_id) == model_id
    options = build_bedrock_converse_options(
        model_id,
        inference_config={"maxTokens": 2048, "temperature": 0.2},
        apply_default_reasoning=False,
    )

    assert options == {"inferenceConfig": {"maxTokens": 2048, "temperature": 0.2}}


def test_kimi_k2_5_keeps_temperature_because_only_verified_lines_are_normalized() -> None:
    """The Moonshot rule is an enumerated allowlist, not a provider prefix."""
    options = build_bedrock_converse_options(
        "moonshotai.kimi-k2.5",
        inference_config={"maxTokens": 2048, "temperature": 0.2},
        apply_default_reasoning=False,
    )

    assert options == {"inferenceConfig": {"maxTokens": 2048, "temperature": 0.2}}


@pytest.mark.parametrize(
    "model_id",
    [
        "global.amazon.ergo-1.0",
        "us.amazon.ergo-1.0",
        "amazon.ergo-1.0",
        "arn:aws:bedrock:us-east-1:123456789012:inference-profile/global.amazon.ergo-1.0",
    ],
)
def test_ergo_converse_options_drop_the_sampling_controls_it_rejects(model_id: str) -> None:
    """Ergo 1.0 rejects ``temperature``, ``topP`` and ``stopSequences`` ("This
    model doesn't support the temperature field") and accepts ``maxTokens``, so
    the shared builder keeps only the output cap."""
    options = build_bedrock_converse_options(
        model_id,
        inference_config={
            "maxTokens": 2048,
            "temperature": 0.2,
            "topP": 0.9,
            "stopSequences": ["END"],
        },
        apply_default_reasoning=False,
    )

    assert options == {"inferenceConfig": {"maxTokens": 2048}}


def test_ergo_with_only_rejected_controls_sends_no_inference_config() -> None:
    """Mission's default ``temperature`` alone leaves nothing to send for Ergo."""
    options = build_bedrock_converse_options(
        "global.amazon.ergo-1.0",
        inference_config={"temperature": 0.2},
        apply_default_reasoning=False,
    )

    assert options == {}


def test_nova_keeps_its_sampling_controls_because_only_ergo_is_normalized() -> None:
    """The Amazon rule is an enumerated allowlist: Nova still takes temperature."""
    options = build_bedrock_converse_options(
        "us.amazon.nova-pro-v1:0",
        inference_config={"maxTokens": 2048, "temperature": 0.2, "topP": 0.9},
        apply_default_reasoning=False,
    )

    assert options == {"inferenceConfig": {"maxTokens": 2048, "temperature": 0.2, "topP": 0.9}}


def test_nova_default_still_translates_to_reasoning_config(tmp_path: Path) -> None:
    """Moving a generation default back to Nova 2 keeps its own dialect intact."""
    config_path = tmp_path / "cdk.json"
    config_path.write_text(
        json.dumps(_bedrock_payload("global.amazon.nova-2-lite-v1:0")),
        encoding="utf-8",
    )

    options = build_bedrock_converse_options(
        "global.amazon.nova-2-lite-v1:0",
        inference_config={"maxTokens": 2048, "temperature": 0.2, "topP": 0.9},
        cdk_json_path=config_path,
    )

    assert "inferenceConfig" not in options
    assert options == {
        "additionalModelRequestFields": {
            "reasoningConfig": {
                "type": "enabled",
                "maxReasoningEffort": "high",
            }
        }
    }


def test_capacity_advisor_default_alone_still_receives_reasoning_translation(
    tmp_path: Path,
) -> None:
    """The converse gate matches either generation default, not only Mission's."""
    config_path = tmp_path / "cdk.json"
    config_path.write_text(
        json.dumps(
            _bedrock_payload(
                mission_model_id="us.example.other-model-v1:0",
                capacity_advisor_model_id="global.amazon.nova-2-lite-v1:0",
            )
        ),
        encoding="utf-8",
    )

    options = build_bedrock_converse_options(
        "global.amazon.nova-2-lite-v1:0",
        cdk_json_path=config_path,
        apply_default_reasoning=True,
    )

    assert options == {
        "additionalModelRequestFields": {
            "reasoningConfig": {
                "type": "enabled",
                "maxReasoningEffort": "high",
            }
        }
    }


def test_defaulted_model_matching_no_configured_default_fails_closed(tmp_path: Path) -> None:
    """A caller-declared default that matches neither knob is a hard error."""
    config_path = tmp_path / "cdk.json"
    config_path.write_text(json.dumps(_bedrock_payload()), encoding="utf-8")

    with pytest.raises(
        bedrock_config.BedrockModelConfigurationError,
        match="Default Bedrock model changed",
    ):
        build_bedrock_converse_options(
            "global.anthropic.claude-mythos-5",
            cdk_json_path=config_path,
            apply_default_reasoning=True,
        )


def test_legacy_claude_models_never_receive_adaptive_thinking(tmp_path: Path) -> None:
    """Pre-4.6 Claude requires ``enabled`` + budget_tokens and rejects adaptive."""
    config_path = tmp_path / "cdk.json"
    config_path.write_text(
        json.dumps(_bedrock_payload("us.anthropic.claude-sonnet-4-5-20250929-v1:0")),
        encoding="utf-8",
    )
    inference_config = {"maxTokens": 2048, "temperature": 0.2}

    options = build_bedrock_converse_options(
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        inference_config=inference_config,
        cdk_json_path=config_path,
    )

    assert options == {"inferenceConfig": inference_config}


def test_ftu_form_error_is_detected_through_the_exception_chain() -> None:
    """The advisor re-raises as RuntimeError, so detection must walk __cause__."""
    from botocore.exceptions import ClientError

    from gco.bedrock import (
        BEDROCK_FTU_FORM_ERROR_CODE,
        BEDROCK_FTU_REMEDIATION,
        is_bedrock_ftu_form_error,
    )

    ftu_error = ClientError(
        {"Error": {"Code": BEDROCK_FTU_FORM_ERROR_CODE, "Message": "not filled"}},
        "Converse",
    )
    assert is_bedrock_ftu_form_error(ftu_error) is True

    with pytest.raises(RuntimeError) as excinfo:
        raise RuntimeError("wrapped") from ftu_error
    wrapped = excinfo.value
    assert is_bedrock_ftu_form_error(wrapped) is True

    unrelated = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "nope"}},
        "Converse",
    )
    assert is_bedrock_ftu_form_error(unrelated) is False
    assert is_bedrock_ftu_form_error(None) is False

    # The remediation must name the account-scoped form, both fix paths, and
    # both generation knobs an operator can repoint.
    assert "put-use-case-for-model-access" in BEDROCK_FTU_REMEDIATION
    assert "model-access.html" in BEDROCK_FTU_REMEDIATION
    assert "mission_default_model_id" in BEDROCK_FTU_REMEDIATION
    assert "capacity_advisor_default_model_id" in BEDROCK_FTU_REMEDIATION


def test_explicit_other_model_keeps_inference_config_without_nova_reasoning(
    tmp_path: Path,
) -> None:
    inference_config = {"maxTokens": 2048, "temperature": 0.2}

    options = build_bedrock_converse_options(
        "us.anthropic.claude-3-haiku-20240307-v1:0",
        inference_config=inference_config,
        cdk_json_path=tmp_path / "missing-cdk.json",
    )

    assert options == {"inferenceConfig": inference_config}


def test_explicit_restricted_claude_keeps_no_canonical_reasoning(
    tmp_path: Path,
) -> None:
    """Explicit Claude remains reasoning-free but still gets request compatibility."""
    inference_config = {"maxTokens": 1024, "temperature": 0.2}

    options = build_bedrock_converse_options(
        _EXPECTED_MISSION_MODEL_ID,
        inference_config=inference_config,
        cdk_json_path=tmp_path / "missing-cdk.json",
        apply_default_reasoning=False,
    )

    assert options == {"inferenceConfig": {"maxTokens": 1024}}


def _bedrock_payload(
    mission_model_id: Any = _EXPECTED_MISSION_MODEL_ID,
    capacity_advisor_model_id: Any = _EXPECTED_CAPACITY_ADVISOR_MODEL_ID,
    claude_code_model_id: Any = _EXPECTED_CLAUDE_CODE_MODEL_ID,
    codex_model_id: Any = _EXPECTED_CODEX_MODEL_ID,
    codex: Any = _EXPECTED_CODEX,
    opencode_model_id: Any = _EXPECTED_OPENCODE_MODEL_ID,
) -> dict[str, Any]:
    return {
        "context": {
            "bedrock": {
                "mission_default_model_id": mission_model_id,
                "capacity_advisor_default_model_id": capacity_advisor_model_id,
                "claude_code_default_model_id": claude_code_model_id,
                "codex_default_model_id": codex_model_id,
                "codex": dict(codex) if isinstance(codex, dict) else codex,
                "opencode_default_model_id": opencode_model_id,
                "generation_reasoning": dict(_EXPECTED_GENERATION_REASONING),
            }
        }
    }


def test_non_nova_canonical_model_never_receives_nova_reasoning(tmp_path: Path) -> None:
    config_path = tmp_path / "cdk.json"
    config_path.write_text(
        json.dumps(_bedrock_payload("us.example.model-v1:0")),
        encoding="utf-8",
    )
    inference_config = {"maxTokens": 512, "temperature": 0.1}

    options = build_bedrock_converse_options(
        "us.example.model-v1:0",
        inference_config=inference_config,
        cdk_json_path=config_path,
    )

    assert options == {"inferenceConfig": inference_config}


def test_source_config_path_requires_checkout_markers(tmp_path: Path, monkeypatch: Any) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    source_config = checkout / "cdk.json"
    markers = (checkout / "app.py", checkout / "pyproject.toml")
    for marker in markers:
        marker.write_text("# checkout marker\n", encoding="utf-8")

    monkeypatch.setattr(bedrock_config, "_SOURCE_CDK_JSON", source_config)
    monkeypatch.setattr(bedrock_config, "_SOURCE_CHECKOUT_MARKERS", markers)

    assert bedrock_config._source_cdk_json_path() == source_config
    markers[-1].unlink()
    assert bedrock_config._source_cdk_json_path() is None


@pytest.mark.parametrize(
    "recorded_files",
    [
        None,
        (),
        (Path("share/gco/not-cdk.json"), Path("share/other/cdk.json")),
    ],
)
def test_installed_config_returns_none_without_recorded_canonical_file(
    recorded_files: tuple[Path, ...] | None,
    monkeypatch: Any,
) -> None:
    class _DistributionWithoutConfig:
        files = recorded_files

        @staticmethod
        def locate_file(_relative_path: Path) -> Path:
            raise AssertionError("an unrelated metadata entry must not be located")

    monkeypatch.setattr(
        bedrock_config.metadata,
        "distribution",
        lambda _name: _DistributionWithoutConfig(),
    )

    assert bedrock_config._installed_cdk_json_path() is None


def test_installed_config_returns_none_when_distribution_is_absent(monkeypatch: Any) -> None:
    def _missing_distribution(_name: str) -> Any:
        raise bedrock_config.metadata.PackageNotFoundError("gco-cli")

    monkeypatch.setattr(bedrock_config.metadata, "distribution", _missing_distribution)

    assert bedrock_config._installed_cdk_json_path() is None


@pytest.mark.parametrize("failure_stage", ["distribution", "locate_file"])
def test_installed_config_wraps_metadata_inspection_errors(
    failure_stage: str, monkeypatch: Any
) -> None:
    cause = OSError(f"broken {failure_stage}")

    class _BrokenDistribution:
        files = (Path("../../../share/gco/cdk.json"),)

        @staticmethod
        def locate_file(_relative_path: Path) -> Path:
            raise cause

    def _distribution(_name: str) -> _BrokenDistribution:
        if failure_stage == "distribution":
            raise cause
        return _BrokenDistribution()

    monkeypatch.setattr(bedrock_config.metadata, "distribution", _distribution)

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config._installed_cdk_json_path()

    assert "Unable to inspect installed gco-cli package data" in str(exc_info.value)
    assert exc_info.value.__cause__ is cause


def test_missing_source_config_does_not_fall_back_to_installed_copy(
    tmp_path: Path, monkeypatch: Any
) -> None:
    missing_source = tmp_path / "checkout" / "cdk.json"
    installed = tmp_path / "installed" / "cdk.json"
    installed.parent.mkdir()
    installed.write_text(json.dumps(_bedrock_payload("installed.model-v1:0")), encoding="utf-8")

    monkeypatch.setattr(bedrock_config, "_source_cdk_json_path", lambda: missing_source)
    monkeypatch.setattr(bedrock_config, "_installed_cdk_json_path", lambda: installed)

    with pytest.raises(
        bedrock_config.BedrockModelConfigurationError,
        match="Canonical Bedrock config is not a file",
    ):
        bedrock_config.get_default_mission_model_id()


def test_installed_config_is_selected_outside_source_checkout(
    tmp_path: Path, monkeypatch: Any
) -> None:
    installed = tmp_path / "installed" / "cdk.json"
    installed.parent.mkdir()
    installed.write_text(
        json.dumps(_bedrock_payload(" installed.model-v1:0 ")),
        encoding="utf-8",
    )

    monkeypatch.setattr(bedrock_config, "_source_cdk_json_path", lambda: None)
    monkeypatch.setattr(bedrock_config, "_installed_cdk_json_path", lambda: installed)

    assert bedrock_config.get_default_mission_model_id() == "installed.model-v1:0"


def test_canonical_config_errors_when_no_owned_path_exists(monkeypatch: Any) -> None:
    monkeypatch.setattr(bedrock_config, "_source_cdk_json_path", lambda: None)
    monkeypatch.setattr(bedrock_config, "_installed_cdk_json_path", lambda: None)

    with pytest.raises(
        bedrock_config.BedrockModelConfigurationError,
        match=re.escape("Could not locate canonical cdk.json"),
    ):
        bedrock_config._canonical_cdk_json_path()


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (None, "document root must be an object"),
        ([], "document root must be an object"),
        ({}, "context must be an object"),
        ({"context": []}, "context must be an object"),
        ({"context": {}}, "context.bedrock must be an object"),
        ({"context": {"bedrock": []}}, "context.bedrock must be an object"),
        (
            {"context": {"bedrock": {}}},
            "mission_default_model_id must be a non-empty string",
        ),
        (_bedrock_payload(None), "mission_default_model_id must be a non-empty string"),
        (_bedrock_payload(42), "mission_default_model_id must be a non-empty string"),
        (_bedrock_payload(""), "mission_default_model_id must be a non-empty string"),
        (_bedrock_payload("   \n"), "mission_default_model_id must be a non-empty string"),
        (
            _bedrock_payload(capacity_advisor_model_id=None),
            "capacity_advisor_default_model_id must be a non-empty string",
        ),
        (
            _bedrock_payload(capacity_advisor_model_id=42),
            "capacity_advisor_default_model_id must be a non-empty string",
        ),
        (
            _bedrock_payload(capacity_advisor_model_id=""),
            "capacity_advisor_default_model_id must be a non-empty string",
        ),
        (
            _bedrock_payload(capacity_advisor_model_id="   \n"),
            "capacity_advisor_default_model_id must be a non-empty string",
        ),
    ],
)
def test_generation_model_payload_validation_fails_closed(
    payload: Any,
    message: str,
) -> None:
    path = Path("/canonical/cdk.json")

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config._bedrock_configuration_from_payload(payload, path)

    assert str(path) in str(exc_info.value)
    assert message in str(exc_info.value)


def test_generation_model_payloads_trim_valid_identifiers() -> None:
    configuration = bedrock_config._bedrock_configuration_from_payload(
        _bedrock_payload("  us.example.model-v1:0\n", "  us.example.other-v2:0 "),
        Path("/canonical/cdk.json"),
    )

    assert configuration.mission_model_id == "us.example.model-v1:0"
    assert configuration.capacity_advisor_model_id == "us.example.other-v2:0"


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (None, "document root must be an object"),
        ({}, "context must be an object"),
        ({"context": {"bedrock": []}}, "context.bedrock must be an object"),
        (
            {"context": {"bedrock": {}}},
            "claude_code_default_model_id must be a non-empty string",
        ),
        (
            _bedrock_payload(claude_code_model_id=None),
            "claude_code_default_model_id must be a non-empty string",
        ),
        (
            _bedrock_payload(claude_code_model_id=42),
            "claude_code_default_model_id must be a non-empty string",
        ),
        (
            _bedrock_payload(claude_code_model_id=""),
            "claude_code_default_model_id must be a non-empty string",
        ),
        (
            _bedrock_payload(claude_code_model_id="   \n"),
            "claude_code_default_model_id must be a non-empty string",
        ),
    ],
)
def test_claude_code_payload_validation_fails_closed(payload: Any, message: str) -> None:
    path = Path("/canonical/cdk.json")

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config._claude_code_model_id_from_payload(payload, path)

    assert str(path) in str(exc_info.value)
    assert message in str(exc_info.value)


def test_missing_claude_code_key_error_names_the_remediation_command() -> None:
    """The upgrade path (older user-edited cdk.json) gets a one-line fix."""
    payload = _bedrock_payload()
    del payload["context"]["bedrock"]["claude_code_default_model_id"]

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config._claude_code_model_id_from_payload(payload, Path("/canonical/cdk.json"))

    assert "gco stacks bedrock set-claude-code-model" in str(exc_info.value)


def test_claude_code_model_payload_trims_valid_identifier() -> None:
    assert (
        bedrock_config._claude_code_model_id_from_payload(
            _bedrock_payload(claude_code_model_id="  us.example.model-v1:0\n"),
            Path("/canonical/cdk.json"),
        )
        == "us.example.model-v1:0"
    )


def test_claude_code_default_survives_malformed_generation_reasoning(
    tmp_path: Path,
) -> None:
    """Claude model resolution excludes the generation reasoning contract."""
    config_path = tmp_path / "cdk.json"
    payload = _bedrock_payload()
    payload["context"]["bedrock"]["generation_reasoning"] = {"effort": "maximum"}
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    assert (
        bedrock_config.get_default_claude_code_model_id(config_path)
        == _EXPECTED_CLAUDE_CODE_MODEL_ID
    )
    with pytest.raises(bedrock_config.BedrockModelConfigurationError):
        bedrock_config.get_default_bedrock_configuration(config_path)


def test_generation_defaults_survive_a_missing_claude_code_key(tmp_path: Path) -> None:
    """Mission/advisor resolution excludes the Claude Code key's contract."""
    config_path = tmp_path / "cdk.json"
    payload = _bedrock_payload()
    del payload["context"]["bedrock"]["claude_code_default_model_id"]
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    assert bedrock_config.get_default_mission_model_id(config_path) == _EXPECTED_MISSION_MODEL_ID
    assert (
        bedrock_config.get_default_capacity_advisor_model_id(config_path)
        == _EXPECTED_CAPACITY_ADVISOR_MODEL_ID
    )
    with pytest.raises(bedrock_config.BedrockModelConfigurationError):
        bedrock_config.get_default_claude_code_model_id(config_path)


@pytest.mark.parametrize(
    ("generation_reasoning", "message"),
    [
        (None, "generation_reasoning must be an object"),
        ([], "generation_reasoning must be an object"),
        ({}, "generation_reasoning must contain only 'effort'"),
        (
            {"effort": "maximum"},
            "generation_reasoning.effort must be one of high, low, medium",
        ),
        (
            {"effort": []},
            "generation_reasoning.effort must be one of high, low, medium",
        ),
        (
            {"effort": {}},
            "generation_reasoning.effort must be one of high, low, medium",
        ),
        (
            {"effort": "high", "budget": 32000},
            "generation_reasoning must contain only 'effort'",
        ),
    ],
)
def test_generation_reasoning_payload_validation_fails_closed(
    generation_reasoning: Any,
    message: str,
) -> None:
    payload = _bedrock_payload()
    payload["context"]["bedrock"]["generation_reasoning"] = generation_reasoning
    path = Path("/canonical/cdk.json")

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config._bedrock_configuration_from_payload(payload, path)

    assert str(path) in str(exc_info.value)
    assert message in str(exc_info.value)


@pytest.mark.parametrize("keep_new_key", [False, True])
def test_legacy_thinking_key_fails_closed_with_migration_guidance(
    keep_new_key: bool,
) -> None:
    payload = _bedrock_payload()
    if not keep_new_key:
        del payload["context"]["bedrock"]["generation_reasoning"]
    payload["context"]["bedrock"]["thinking"] = {"effort": "high"}

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config._bedrock_configuration_from_payload(
            payload,
            Path("/canonical/cdk.json"),
        )

    message = str(exc_info.value)
    assert "context.bedrock.thinking" in message
    assert "Rename 'thinking' to 'generation_reasoning'" in message
    assert "remove the 'thinking' key" in message


@pytest.mark.parametrize("path_kind", ["missing", "directory"])
def test_explicit_config_must_be_a_file(tmp_path: Path, path_kind: str) -> None:
    path = tmp_path / path_kind
    if path_kind == "directory":
        path.mkdir()

    with pytest.raises(
        bedrock_config.BedrockModelConfigurationError,
        match="Canonical Bedrock config is not a file",
    ):
        bedrock_config.get_default_mission_model_id(path)


@pytest.mark.parametrize("error_type", [OSError, UnicodeError])
def test_unreadable_config_is_wrapped(
    tmp_path: Path,
    monkeypatch: Any,
    error_type: type[Exception],
) -> None:
    path = tmp_path / "cdk.json"
    path.write_text("{}", encoding="utf-8")
    cause = error_type("cannot decode canonical config")

    def _unreadable(_path: Path, **_kwargs: Any) -> str:
        raise cause

    monkeypatch.setattr(Path, "read_text", _unreadable)

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config.get_default_mission_model_id(path)

    assert "Unable to read" in str(exc_info.value)
    assert exc_info.value.__cause__ is cause


def test_invalid_json_is_wrapped_with_decode_error(tmp_path: Path) -> None:
    path = tmp_path / "cdk.json"
    path.write_text("{not-json", encoding="utf-8")

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config.get_default_mission_model_id(path)

    assert "Invalid JSON" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, json.JSONDecodeError)


def test_explicit_valid_config_does_not_consult_implicit_path(
    tmp_path: Path, monkeypatch: Any
) -> None:
    path = tmp_path / "cdk.json"
    path.write_text(
        json.dumps(_bedrock_payload(" explicit.model-v2:0 ")),
        encoding="utf-8",
    )

    def _unexpected_implicit_resolution() -> Path:
        raise AssertionError("an explicit path must bypass canonical discovery")

    monkeypatch.setattr(
        bedrock_config,
        "_canonical_cdk_json_path",
        _unexpected_implicit_resolution,
    )

    assert bedrock_config.get_default_mission_model_id(path) == "explicit.model-v2:0"


# ---------------------------------------------------------------------------
# Codex default validation and failure-domain isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            _bedrock_payload(codex_model_id=None),
            "codex_default_model_id must be a non-empty string",
        ),
        (
            _bedrock_payload(codex_model_id=42),
            "codex_default_model_id must be a non-empty string",
        ),
        (
            _bedrock_payload(codex_model_id=""),
            "codex_default_model_id must be a non-empty string",
        ),
        (
            _bedrock_payload(codex_model_id=" \n"),
            "codex_default_model_id must be a non-empty string",
        ),
        (_bedrock_payload(codex=None), "context.bedrock.codex must be an object"),
        (_bedrock_payload(codex=[]), "context.bedrock.codex must be an object"),
        (_bedrock_payload(codex={}), "codex must contain only 'reasoning_effort'"),
        (
            _bedrock_payload(codex={"reasoning_effort": "maximum"}),
            "codex.reasoning_effort must be one of high, low, medium, minimal, xhigh",
        ),
        (
            _bedrock_payload(codex={"reasoning_effort": []}),
            "codex.reasoning_effort must be one of high, low, medium, minimal, xhigh",
        ),
        (
            _bedrock_payload(codex={"reasoning_effort": "xhigh", "service_tier": "fast"}),
            "codex must contain only 'reasoning_effort'",
        ),
    ],
)
def test_codex_payload_validation_fails_closed(payload: Any, message: str) -> None:
    path = Path("/canonical/cdk.json")

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config._codex_configuration_from_payload(payload, path)

    assert str(path) in str(exc_info.value)
    assert message in str(exc_info.value)


def test_codex_payload_trims_the_model_and_preserves_xhigh() -> None:
    configuration = bedrock_config._codex_configuration_from_payload(
        _bedrock_payload(codex_model_id="  global.openai.gpt-6.2-sol\n"),
        Path("/canonical/cdk.json"),
    )

    assert configuration.model_id == _EXPECTED_CODEX_MODEL_ID
    assert configuration.reasoning_effort == "xhigh"


def test_codex_defaults_ignore_other_consumers_malformed_configuration(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "cdk.json"
    payload = _bedrock_payload(claude_code_model_id=None)
    payload["context"]["bedrock"]["generation_reasoning"] = {"effort": "maximum"}
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    assert get_default_codex_model_id(config_path) == _EXPECTED_CODEX_MODEL_ID
    assert get_default_codex_reasoning_effort(config_path) == "xhigh"
    with pytest.raises(bedrock_config.BedrockModelConfigurationError):
        get_default_bedrock_configuration(config_path)
    with pytest.raises(bedrock_config.BedrockModelConfigurationError):
        get_default_claude_code_model_id(config_path)


def test_generation_and_claude_defaults_ignore_malformed_codex_configuration(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "cdk.json"
    payload = _bedrock_payload(codex={"reasoning_effort": "maximum"})
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    assert get_default_mission_model_id(config_path) == _EXPECTED_MISSION_MODEL_ID
    assert get_default_capacity_advisor_model_id(config_path) == _EXPECTED_CAPACITY_ADVISOR_MODEL_ID
    assert get_default_claude_code_model_id(config_path) == _EXPECTED_CLAUDE_CODE_MODEL_ID
    with pytest.raises(bedrock_config.BedrockModelConfigurationError):
        get_default_codex_configuration(config_path)


def test_other_defaults_survive_missing_codex_keys(tmp_path: Path) -> None:
    config_path = tmp_path / "cdk.json"
    payload = _bedrock_payload()
    del payload["context"]["bedrock"]["codex_default_model_id"]
    del payload["context"]["bedrock"]["codex"]
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    assert get_default_mission_model_id(config_path) == _EXPECTED_MISSION_MODEL_ID
    assert get_default_claude_code_model_id(config_path) == _EXPECTED_CLAUDE_CODE_MODEL_ID
    with pytest.raises(bedrock_config.BedrockModelConfigurationError):
        get_default_codex_configuration(config_path)


# ---------------------------------------------------------------------------
# OpenCode default validation and failure-domain isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model_id", [None, 42, "", " \n"], ids=("absent", "int", "empty", "blank"))
def test_opencode_payload_validation_fails_closed_and_names_the_setter(model_id: Any) -> None:
    path = Path("/canonical/cdk.json")

    with pytest.raises(bedrock_config.BedrockModelConfigurationError) as exc_info:
        bedrock_config._opencode_model_id_from_payload(
            _bedrock_payload(opencode_model_id=model_id),
            path,
        )

    message = str(exc_info.value)
    assert str(path) in message
    assert "context.bedrock.opencode_default_model_id must be a non-empty string" in message
    assert "gco stacks bedrock set-opencode-model <model-id>" in message


def test_opencode_payload_trims_the_model() -> None:
    model_id = bedrock_config._opencode_model_id_from_payload(
        _bedrock_payload(opencode_model_id="  us.moonshotai.kimi-k3\n"),
        Path("/canonical/cdk.json"),
    )

    assert model_id == "us.moonshotai.kimi-k3"


def test_opencode_default_ignores_other_consumers_malformed_configuration(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "cdk.json"
    payload = _bedrock_payload(claude_code_model_id=None, codex={"reasoning_effort": "maximum"})
    payload["context"]["bedrock"]["generation_reasoning"] = {"effort": "maximum"}
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    assert get_default_opencode_model_id(config_path) == _EXPECTED_OPENCODE_MODEL_ID
    with pytest.raises(bedrock_config.BedrockModelConfigurationError):
        get_default_bedrock_configuration(config_path)
    with pytest.raises(bedrock_config.BedrockModelConfigurationError):
        get_default_claude_code_model_id(config_path)
    with pytest.raises(bedrock_config.BedrockModelConfigurationError):
        get_default_codex_configuration(config_path)


def test_other_defaults_survive_a_malformed_or_missing_opencode_key(tmp_path: Path) -> None:
    config_path = tmp_path / "cdk.json"
    config_path.write_text(json.dumps(_bedrock_payload(opencode_model_id=7)), encoding="utf-8")

    assert get_default_mission_model_id(config_path) == _EXPECTED_MISSION_MODEL_ID
    assert get_default_capacity_advisor_model_id(config_path) == _EXPECTED_CAPACITY_ADVISOR_MODEL_ID
    assert get_default_claude_code_model_id(config_path) == _EXPECTED_CLAUDE_CODE_MODEL_ID
    assert get_default_codex_model_id(config_path) == _EXPECTED_CODEX_MODEL_ID
    with pytest.raises(bedrock_config.BedrockModelConfigurationError):
        get_default_opencode_model_id(config_path)

    payload = _bedrock_payload()
    del payload["context"]["bedrock"]["opencode_default_model_id"]
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    assert get_default_codex_reasoning_effort(config_path) == "xhigh"
    with pytest.raises(bedrock_config.BedrockModelConfigurationError, match="set-opencode-model"):
        get_default_opencode_model_id(config_path)
