"""The retention of the log groups AWS services create for GCO
(`gco/cloudwatch_logs_config.py`): cdk.json `cloudwatch_logs` defaults to 30
days, which a cdk.json without the block (every earlier release, the
`v8.23.0` fixture among them) gets; `retention_days` must be an integer
CloudWatch Logs accepts (the 22 periods of PutRetentionPolicy, no booleans,
strings or "never expire"); `_comment*` keys are documentation, unknown keys
are named with their path, and a non-object block is refused. `ConfigLoader`
validates the block with the rest of cdk.json and returns it from
`get_cloudwatch_logs_config`, and the shipped cdk.json spells out the default.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from gco.cloudwatch_logs_config import (
    CLOUDWATCH_LOGS_CONTEXT_KEY,
    CLOUDWATCH_LOGS_DEFAULTS,
    CLOUDWATCH_LOGS_RETENTION_DAYS,
    CloudWatchLogsConfigError,
    validate_cloudwatch_logs_config,
)
from gco.config.config_loader import BLOCK_KEYS, ConfigLoader, ConfigValidationError
from tests._config_fakes import ContextApp

ROOT = Path(__file__).resolve().parent.parent
SHIPPED_CDK_JSON = ROOT / "cdk.json"
RELEASED_CDK_JSON = ROOT / "tests" / "fixtures" / "cdk_json" / "v8.23.0.json"


def _context(path: Path = SHIPPED_CDK_JSON, **overrides: Any) -> dict[str, Any]:
    context: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))["context"]
    context.update(overrides)
    return context


class TestDefaults:
    def test_the_default_is_thirty_days(self) -> None:
        assert CLOUDWATCH_LOGS_DEFAULTS == {"retention_days": 30}

    def test_the_allowed_periods_are_the_ones_cloudwatch_logs_accepts(self) -> None:
        """PutRetentionPolicy's retentionInDays values, in order."""
        assert CLOUDWATCH_LOGS_RETENTION_DAYS == (
            1,
            3,
            5,
            7,
            14,
            30,
            60,
            90,
            120,
            150,
            180,
            365,
            400,
            545,
            731,
            1096,
            1827,
            2192,
            2557,
            2922,
            3288,
            3653,
        )

    def test_the_shipped_cdk_json_spells_out_the_default(self) -> None:
        context = _context()
        assert context[CLOUDWATCH_LOGS_CONTEXT_KEY] == CLOUDWATCH_LOGS_DEFAULTS
        assert f"_comment_{CLOUDWATCH_LOGS_CONTEXT_KEY}" in context

    def test_the_loader_allows_exactly_the_block_keys(self) -> None:
        assert BLOCK_KEYS[CLOUDWATCH_LOGS_CONTEXT_KEY] == frozenset(CLOUDWATCH_LOGS_DEFAULTS)


class TestValidation:
    def test_absent_block_is_the_default(self) -> None:
        assert validate_cloudwatch_logs_config(None) == CLOUDWATCH_LOGS_DEFAULTS

    def test_an_empty_block_keeps_the_default(self) -> None:
        assert validate_cloudwatch_logs_config({}) == CLOUDWATCH_LOGS_DEFAULTS

    def test_comment_keys_are_documentation(self) -> None:
        merged = validate_cloudwatch_logs_config({"_comment_retention_days": "days"})
        assert merged == CLOUDWATCH_LOGS_DEFAULTS

    def test_the_result_is_a_copy(self) -> None:
        merged = validate_cloudwatch_logs_config(None)
        merged["retention_days"] = 1
        assert CLOUDWATCH_LOGS_DEFAULTS["retention_days"] == 30

    @pytest.mark.parametrize("days", CLOUDWATCH_LOGS_RETENTION_DAYS)
    def test_every_period_cloudwatch_logs_accepts_is_returned(self, days: int) -> None:
        assert validate_cloudwatch_logs_config({"retention_days": days}) == {"retention_days": days}

    @pytest.mark.parametrize("days", [0, 2, 31, 3654, 9999, -1, True, "30", 30.0, None])
    def test_any_other_retention_is_refused(self, days: object) -> None:
        with pytest.raises(
            CloudWatchLogsConfigError,
            match=r"cloudwatch_logs\.retention_days must be one of the retention periods "
            r"CloudWatch Logs accepts \(1, 3, 5, .*, 3653\), got ",
        ):
            validate_cloudwatch_logs_config({"retention_days": days})

    @pytest.mark.parametrize("raw", [30, "30", ["retention_days"], True])
    def test_non_object_block_is_refused(self, raw: object) -> None:
        with pytest.raises(CloudWatchLogsConfigError, match="cloudwatch_logs must be an object"):
            validate_cloudwatch_logs_config(raw)

    def test_unknown_key_is_named_with_its_path(self) -> None:
        with pytest.raises(
            CloudWatchLogsConfigError,
            match=r"unknown key\(s\): cloudwatch_logs\.retention; "
            r"allowed keys: cloudwatch_logs\.retention_days$",
        ):
            validate_cloudwatch_logs_config({"retention": 30})


class TestConfigLoader:
    def test_the_shipped_cdk_json_resolves_the_default_without_warnings(self) -> None:
        config = ConfigLoader(ContextApp(_context()))
        assert config.get_cloudwatch_logs_config() == {"retention_days": 30}
        assert config.warnings == []

    def test_a_cdk_json_without_the_block_gets_the_default(self) -> None:
        """An upgraded deployment keeps its cdk.json, which predates the block."""
        context = _context(RELEASED_CDK_JSON)
        assert CLOUDWATCH_LOGS_CONTEXT_KEY not in context
        assert ConfigLoader(ContextApp(context)).get_cloudwatch_logs_config() == {
            "retention_days": 30
        }

    def test_a_configured_retention_is_returned(self) -> None:
        config = ConfigLoader(ContextApp(_context(cloudwatch_logs={"retention_days": 365})))
        assert config.get_cloudwatch_logs_config() == {"retention_days": 365}

    def test_an_invalid_retention_fails_validation(self) -> None:
        with pytest.raises(ConfigValidationError, match=r"cloudwatch_logs\.retention_days"):
            ConfigLoader(ContextApp(_context(cloudwatch_logs={"retention_days": 45})))

    def test_an_unknown_key_fails_the_block_shape_check(self) -> None:
        with pytest.raises(
            ConfigValidationError,
            match=r"cloudwatch_logs contains unknown key\(s\): cloudwatch_logs\.retention_in_days",
        ):
            ConfigLoader(ContextApp(_context(cloudwatch_logs={"retention_in_days": 30})))
