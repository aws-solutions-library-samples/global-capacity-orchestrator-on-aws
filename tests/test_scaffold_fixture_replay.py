"""Replay captured Bedrock model output through the scaffolder pipeline.
Cross-model regression net for the scaffolder pipeline. Replays every captured
[Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html)
model response under `tests/fixtures/scaffold_responses/*.json` through
`_parse_response` -> `_normalize_sampled_criteria` -> `validate_criteria` ->
`_validate_sampled_criteria_context` and asserts the round-trip succeeds. Each
test id is `<model_slug>::<directive_slug>` so a regression points directly at
the (model, directive) pair that broke. New fixtures captured via
`scripts/capture_scaffold_fixtures.py` automatically join the parametrize
matrix on the next run; see `tests/fixtures/scaffold_responses/README.md` for
the runbook.

The Mission scaffolder's sampling path is sensitive to the shapes a model emits.
``scripts/capture_scaffold_fixtures.py`` writes one JSON file per model, and the
strict shared loader rejects malformed files or fixtures missing any canonical
capture.  This test drives every validated (model, directive) pair through the
same parse, normalization, autofix, and validation pipeline used live.
"""

from __future__ import annotations

import pytest

from gco_mcp.mission import criteria_scaffold
from gco_mcp.mission.validation import validate_criteria
from tests._scaffold_replay import (
    CANONICAL_CAPTURE_SLUGS,
    FIXTURES,
    FIXTURES_BY_MODEL,
    REPLAY_CASES,
)

# Match the scaffolder's max-criteria cap so replay applies the same truncation
# as live ``generate_sampled_criteria``.  Five is its documented fallback.
_MAX = getattr(criteria_scaffold, "DEFAULT_MAX_CRITERIA", 5)


@pytest.mark.parametrize(
    ("model_id", "directive", "allowlist", "raw_response"),
    [
        (
            case.model_id,
            case.directive,
            list(case.allowlist),
            case.raw_response,
        )
        for case in REPLAY_CASES
    ],
    ids=[case.test_id for case in REPLAY_CASES],
)
def test_captured_response_round_trips_through_scaffolder(
    model_id: str,
    directive: str,
    allowlist: list[str],
    raw_response: str,
) -> None:
    """Every captured response must survive the full scaffolder pipeline."""
    assert model_id
    assert directive
    assert allowlist

    parsed = criteria_scaffold._parse_response(raw_response)
    if len(parsed) > _MAX:
        parsed = parsed[:_MAX]
    parsed = criteria_scaffold._normalize_sampled_criteria(parsed)

    validated = validate_criteria(parsed)
    criteria_scaffold._validate_sampled_criteria_context(
        validated,
        directive=directive,
        allowlist=allowlist,
    )
    assert validated


def test_fixture_catalog_contains_every_canonical_capture() -> None:
    """No checked-in model fixture may silently omit a canonical branch."""
    assert FIXTURES
    required_slugs = set(CANONICAL_CAPTURE_SLUGS)
    for fixture in FIXTURES:
        assert required_slugs <= {capture.slug for capture in fixture.captures}, fixture.model_id


def test_fixture_catalog_covers_the_maintained_capture_registry() -> None:
    """Every default/curated model remains represented by an exact fixture."""
    from scripts.capture_scaffold_fixtures import _default_models

    missing = sorted(set(_default_models()) - FIXTURES_BY_MODEL.keys())
    assert missing == []
