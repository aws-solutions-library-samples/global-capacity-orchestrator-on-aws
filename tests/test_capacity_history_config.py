"""Tests for the `historical.*` config getters and validation in
gco/config/config_loader.py.

Tests for gco/config/config_loader.py historical capacity surface config block.
Covers defaults (feature off), partial override merging, and validation errors
for the optional cdk.json "historical" block.
"""

import re

import aws_cdk as cdk
import pytest

from cli.capacity.history import (
    SUPPORTED_SPOT_SCORE_TARGET_CAPACITIES,
    metric_field_for_target_capacity,
)
from gco.config.config_loader import (
    SUPPORTABILITY_DEFAULTS,
    ConfigLoader,
    ConfigValidationError,
    _supportability_defaults,
)
from scripts.accelerator_catalog import Catalog

SUPPORTABILITY_EXCLUSIONS = frozenset(
    {
        "trn1.2xlarge",
        "trn1.32xlarge",
        "trn1n.32xlarge",
        "inf1.24xlarge",
        "inf1.2xlarge",
        "inf1.6xlarge",
        "inf1.xlarge",
        "inf2.24xlarge",
        "inf2.48xlarge",
        "inf2.8xlarge",
        "inf2.xlarge",
        "p3dn.24xlarge",
        "p4d.24xlarge",
        "p4de.24xlarge",
    }
)


def _loader(valid_cdk_context, historical=None):
    context = dict(valid_cdk_context)
    if historical is not None:
        context["historical"] = historical
    return ConfigLoader(cdk.App(context=context))


class TestDefaults:
    def test_disabled_by_default(self, valid_cdk_context):
        loader = _loader(valid_cdk_context)
        assert loader.get_capacity_history_enabled() is False
        cfg = loader.get_capacity_history_config()
        assert cfg["enabled"] is False
        assert cfg["retention_days"] == 90
        assert cfg["poll_interval_minutes"] == 15
        assert cfg["capacity_block_duration_hours"] == 24
        assert cfg["capacity_block_long_duration_hours"] == 168
        expected_types = list(Catalog.load().instance_types)
        assert cfg["watch_instance_types"] == expected_types
        assert cfg["enabled_regions"] == []
        assert cfg["additional_regions"] == []
        assert cfg["spot_score_target_capacities"] == [1, 10, 50]

    def test_the_shipped_file_turns_it_on(self):
        """The docs' "on" is the committed cdk.json; leaving the key out means off."""
        import json
        from pathlib import Path

        context = json.loads(
            (Path(__file__).resolve().parents[1] / "cdk.json").read_text(encoding="utf-8")
        )["context"]
        assert context["historical"]["enabled"] is True
        assert ConfigLoader(cdk.App(context=context)).get_capacity_history_enabled() is True

    def test_default_target_capacities_are_the_supported_set(self, valid_cdk_context):
        # The default selects every supported capacity, and each one resolves
        # to a statically declared metric field. If the supported set in
        # cli/capacity/history.py moves, this default must move with it.
        cfg = _loader(valid_cdk_context).get_capacity_history_config()
        assert cfg["spot_score_target_capacities"] == list(SUPPORTED_SPOT_SCORE_TARGET_CAPACITIES)
        for capacity in cfg["spot_score_target_capacities"]:
            assert metric_field_for_target_capacity(capacity)

    def test_default_watch_instance_types_are_well_formed(self, valid_cdk_context):
        # Guard the default watch list shape so an accidental edit (dupes,
        # typos, stray whitespace) is caught here rather than at deploy time.
        cfg = _loader(valid_cdk_context).get_capacity_history_config()
        types = cfg["watch_instance_types"]
        assert len(types) == len(set(types)), "duplicate instance types"
        pattern = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)?\.[a-z0-9]+$")
        malformed = [t for t in types if not pattern.match(t)]
        assert not malformed, malformed
        families = {t.split(".", 1)[0] for t in types}
        for fam in (
            "p4d",
            "p4de",
            "p5",
            "p5e",
            "p6-b200",
            "g5",
            "g5g",
            "g6",
            "g6e",
            "g7e",
            "trn1",
            "inf1",
            "inf2",
        ):
            assert fam in families, fam


class TestEnabledOverride:
    def test_partial_override_merges_defaults(self, valid_cdk_context):
        loader = _loader(valid_cdk_context, {"enabled": True, "poll_interval_minutes": 5})
        assert loader.get_capacity_history_enabled() is True
        cfg = loader.get_capacity_history_config()
        assert cfg["poll_interval_minutes"] == 5
        assert cfg["retention_days"] == 90
        expected_types = list(Catalog.load().instance_types)
        assert cfg["watch_instance_types"] == expected_types

    def test_block_duration_overrides_merge(self, valid_cdk_context):
        loader = _loader(
            valid_cdk_context,
            {"capacity_block_duration_hours": 48, "capacity_block_long_duration_hours": 0},
        )
        cfg = loader.get_capacity_history_config()
        assert cfg["capacity_block_duration_hours"] == 48
        # 0 is a valid value: it disables the long probe.
        assert cfg["capacity_block_long_duration_hours"] == 0

    def test_target_capacity_subset_override_merges(self, valid_cdk_context):
        # A subset of the supported set is valid and replaces the default
        # list wholesale while every other default survives the merge.
        loader = _loader(valid_cdk_context, {"spot_score_target_capacities": [1, 10]})
        cfg = loader.get_capacity_history_config()
        assert cfg["spot_score_target_capacities"] == [1, 10]
        assert cfg["retention_days"] == 90
        assert cfg["watch_instance_types"] == list(Catalog.load().instance_types)

    def test_single_supported_capacity_is_valid(self, valid_cdk_context):
        loader = _loader(valid_cdk_context, {"spot_score_target_capacities": [50]})
        assert loader.get_capacity_history_config()["spot_score_target_capacities"] == [50]


class TestValidation:
    @pytest.mark.parametrize(
        "historical",
        [
            {"enabled": "yes"},
            {"launch_outcomes": "yes"},
            {"launch_outcomes": 1},
            {"retention_days": 0},
            {"retention_days": -1},
            {"poll_interval_minutes": "x"},
            {"capacity_block_duration_hours": 0},
            {"capacity_block_duration_hours": -1},
            {"capacity_block_duration_hours": "x"},
            {"capacity_block_long_duration_hours": -1},
            {"capacity_block_long_duration_hours": "x"},
            {"watch_instance_types": "g5.xlarge"},
            {"watch_instance_types": [1, 2]},
            {"enabled_regions": ["not-a-region"]},
            {"enabled_regions": ["cn-north-1"]},
            {"additional_regions": "eu-west-1"},
            {"additional_regions": [1]},
            {"additional_regions": ["not-a-region"]},
            {"additional_regions": ["us-gov-west-1"]},
            {"spot_score_target_capacities": []},
            {"spot_score_target_capacities": "10"},
            {"spot_score_target_capacities": 10},
            {"spot_score_target_capacities": [0]},
            {"spot_score_target_capacities": [-1]},
            {"spot_score_target_capacities": [1.5]},
            {"spot_score_target_capacities": ["10"]},
            {"spot_score_target_capacities": [True]},
            {"spot_score_target_capacities": [1, 7]},
        ],
    )
    def test_invalid_historical_raises(self, valid_cdk_context, historical):
        with pytest.raises(ConfigValidationError):
            _loader(valid_cdk_context, historical)

    def test_long_duration_zero_is_valid(self, valid_cdk_context):
        # 0 disables the long probe and must not raise.
        loader = _loader(valid_cdk_context, {"capacity_block_long_duration_hours": 0})
        assert loader.get_capacity_history_config()["capacity_block_long_duration_hours"] == 0

    def test_unsupported_capacity_error_names_value_and_supported_set(self, valid_cdk_context):
        # The error must let an operator fix the typo without reading code:
        # the offending value and the full supported set are both named.
        with pytest.raises(ConfigValidationError) as excinfo:
            _loader(valid_cdk_context, {"spot_score_target_capacities": [1, 7]})
        message = str(excinfo.value)
        assert "spot_score_target_capacities" in message
        assert "7" in message
        assert str(list(SUPPORTED_SPOT_SCORE_TARGET_CAPACITIES)) in message

    def test_malformed_capacity_list_error_names_the_value(self, valid_cdk_context):
        with pytest.raises(
            ConfigValidationError,
            match=r"non-empty list of positive integers.*\[True\]",
        ):
            _loader(valid_cdk_context, {"spot_score_target_capacities": [True]})


class TestLaunchOutcomes:
    """``historical.launch_outcomes``: the CloudTrail read, on unless turned off."""

    def test_on_by_default_and_in_the_shipped_file(self, valid_cdk_context):
        import json
        from pathlib import Path

        assert _loader(valid_cdk_context).get_capacity_history_config()["launch_outcomes"] is True
        context = json.loads(
            (Path(__file__).resolve().parents[1] / "cdk.json").read_text(encoding="utf-8")
        )["context"]
        assert context["historical"]["launch_outcomes"] is True

    def test_it_can_be_turned_off(self, valid_cdk_context):
        loader = _loader(valid_cdk_context, {"launch_outcomes": False})
        assert loader.get_capacity_history_config()["launch_outcomes"] is False

    def test_a_value_that_is_not_a_bool_is_refused_by_path(self, valid_cdk_context):
        with pytest.raises(
            ConfigValidationError, match=re.escape("historical.launch_outcomes must be a bool")
        ):
            _loader(valid_cdk_context, {"launch_outcomes": "false"})


class TestCapacityBlockAlerts:
    """``historical.capacity_block_alerts``: off by default, merged key by key."""

    def test_off_by_default_and_in_the_shipped_file(self, valid_cdk_context):
        import json
        from pathlib import Path

        off = {"enabled": False, "instance_types": []}
        cfg = _loader(valid_cdk_context).get_capacity_history_config()
        assert cfg["capacity_block_alerts"] == off
        context = json.loads(
            (Path(__file__).resolve().parents[1] / "cdk.json").read_text(encoding="utf-8")
        )["context"]
        assert context["historical"]["capacity_block_alerts"] == off

    def test_a_partial_block_keeps_the_other_defaults(self, valid_cdk_context):
        loader = _loader(valid_cdk_context, {"capacity_block_alerts": {"enabled": True}})
        cfg = loader.get_capacity_history_config()
        assert cfg["capacity_block_alerts"] == {"enabled": True, "instance_types": []}
        assert cfg["retention_days"] == 90

    def test_watched_types_are_accepted(self, valid_cdk_context):
        alerts = {"enabled": True, "instance_types": ["p5.48xlarge", "trn2.48xlarge"]}
        loader = _loader(valid_cdk_context, {"capacity_block_alerts": alerts})
        assert loader.get_capacity_history_config()["capacity_block_alerts"] == alerts

    @pytest.mark.parametrize(
        ("alerts", "message"),
        [
            ("on", "historical.capacity_block_alerts must be an object"),
            ({"enabled": "yes"}, "historical.capacity_block_alerts.enabled must be a bool"),
            (
                {"instance_types": "p5.48xlarge"},
                "historical.capacity_block_alerts.instance_types must be a list of strings",
            ),
            ({"instance_types": [5]}, "must be a list of strings"),
            ({"email": "ops@example.com"}, "historical.capacity_block_alerts.email"),
        ],
    )
    def test_a_malformed_block_is_refused(self, valid_cdk_context, alerts, message):
        with pytest.raises(ConfigValidationError, match=re.escape(message)):
            _loader(valid_cdk_context, {"capacity_block_alerts": alerts})

    def test_an_unwatched_type_is_refused_by_name(self, valid_cdk_context):
        historical = {
            "watch_instance_types": ["g5.xlarge", "p5.48xlarge"],
            "capacity_block_alerts": {"instance_types": ["p5.48xlarge", "trn2.48xlarge"]},
        }
        with pytest.raises(ConfigValidationError) as excinfo:
            _loader(valid_cdk_context, historical)
        message = str(excinfo.value)
        assert "historical.capacity_block_alerts.instance_types lists trn2.48xlarge" in message
        assert "p5.48xlarge" not in message
        assert "leave the list empty to alert on every watched type" in message


class TestAdditionalRegions:
    """``historical.additional_regions``: Regions polled on top of the deployed ones.

    ``valid_cdk_context`` deploys to us-east-1 and us-west-2 with the global
    stack, which runs the poller, in us-east-2.
    """

    def test_regions_without_a_cluster_are_accepted(self, valid_cdk_context):
        loader = _loader(valid_cdk_context, {"additional_regions": ["eu-west-1", "ap-northeast-1"]})
        assert loader.get_capacity_history_config()["additional_regions"] == [
            "eu-west-1",
            "ap-northeast-1",
        ]
        assert not [w for w in loader.warnings if "additional_regions" in w]

    @pytest.mark.parametrize("field", ["enabled_regions", "additional_regions"])
    def test_a_region_of_another_partition_is_refused(self, valid_cdk_context, field):
        # The poller reaches every Region from the global stack's account and
        # partition, so a China Region could only ever fail its probes.
        with pytest.raises(ConfigValidationError) as excinfo:
            _loader(valid_cdk_context, {field: ["cn-north-1"]})
        message = str(excinfo.value)
        assert f"historical.{field} contains cn-north-1" in message
        assert "aws-cn" in message
        assert "us-east-2 (aws)" in message

    def test_a_region_the_poller_already_covers_warns(self, valid_cdk_context):
        loader = _loader(valid_cdk_context, {"additional_regions": ["us-west-2", "eu-west-1"]})
        warnings = [w for w in loader.warnings if "additional_regions" in w]
        assert len(warnings) == 1
        assert "lists us-west-2, which the poller already covers" in warnings[0]

    def test_enabled_regions_replace_the_deployed_ones_in_that_check(self, valid_cdk_context):
        loader = _loader(
            valid_cdk_context,
            {"enabled_regions": ["eu-west-1"], "additional_regions": ["us-west-2", "eu-west-1"]},
        )
        warnings = [w for w in loader.warnings if "additional_regions" in w]
        assert len(warnings) == 1
        assert "lists eu-west-1" in warnings[0]


class TestSupportability:
    """Nested ``historical.supportability`` defaults, merge and validation."""

    def test_defaults_are_off_and_complete(self, valid_cdk_context):
        cfg = _loader(valid_cdk_context).get_capacity_history_config()["supportability"]
        assert cfg == {
            "enabled": False,
            "home_region": None,
            "poll_interval_minutes": 60,
            "amounts": [1, 4],
            "instance_types": SUPPORTABILITY_DEFAULTS["instance_types"],
            "max_calls_per_hour": 40,
            "retention_days": 7,
        }
        assert len(cfg["instance_types"]) == 67

    @pytest.mark.parametrize(
        "block",
        [
            {"enabled": True},
            {"home_region": "us-east-2"},
            {"home_region": None},
            {"poll_interval_minutes": 30},
            {"amounts": [1]},
            {"max_calls_per_hour": 10},
            {"retention_days": 1},
        ],
    )
    def test_each_single_key_block_retains_the_other_defaults(self, valid_cdk_context, block):
        historical = {"enabled": True, "supportability": block}
        cfg = _loader(valid_cdk_context, historical).get_capacity_history_config()
        supportability = cfg["supportability"]
        for key, value in block.items():
            assert supportability[key] == value
        for key in (
            "enabled",
            "home_region",
            "poll_interval_minutes",
            "amounts",
            "instance_types",
            "max_calls_per_hour",
            "retention_days",
        ):
            if key not in block:
                assert (
                    supportability[key]
                    == {
                        "enabled": False,
                        "home_region": None,
                        "poll_interval_minutes": 60,
                        "amounts": [1, 4],
                        "instance_types": SUPPORTABILITY_DEFAULTS["instance_types"],
                        "max_calls_per_hour": 40,
                        "retention_days": 7,
                    }[key]
                )

    def test_empty_block_retains_defaults(self, valid_cdk_context):
        cfg = _loader(
            valid_cdk_context, {"enabled": True, "supportability": {}}
        ).get_capacity_history_config()
        assert cfg["supportability"]["amounts"] == [1, 4]
        assert cfg["supportability"]["max_calls_per_hour"] == 40

    def test_explicit_instance_types_replace_the_default(self, valid_cdk_context):
        import json
        from pathlib import Path

        context = json.loads(
            (Path(__file__).resolve().parents[1] / "cdk.json").read_text(encoding="utf-8")
        )["context"]
        watch = context["historical"]["watch_instance_types"]
        assert len(watch) == 81
        cfg = _loader(
            valid_cdk_context,
            {"enabled": True, "supportability": {"instance_types": watch}},
        ).get_capacity_history_config()
        assert cfg["supportability"]["instance_types"] == watch

    def test_instance_types_need_not_be_in_the_watch_list(self, valid_cdk_context):
        configured = ["g5.xlarge", "future-accelerator.48xlarge"]
        cfg = _loader(
            valid_cdk_context,
            {"enabled": True, "supportability": {"instance_types": configured}},
        ).get_capacity_history_config()
        assert cfg["supportability"]["instance_types"] == configured

    def test_shipped_instance_types_match_the_config_loader_default(self):
        import json
        from pathlib import Path

        context = json.loads(
            (Path(__file__).resolve().parents[1] / "cdk.json").read_text(encoding="utf-8")
        )["context"]
        shipped = context["historical"]["supportability"]["instance_types"]
        watch = context["historical"]["watch_instance_types"]
        assert len(watch) == 81
        assert len(shipped) == 67
        assert len(shipped) == len(set(shipped))
        assert shipped == SUPPORTABILITY_DEFAULTS["instance_types"]
        assert set(shipped) == set(watch) - SUPPORTABILITY_EXCLUSIONS

    def test_default_lists_are_copied(self):
        first = _supportability_defaults()
        second = _supportability_defaults()
        first["amounts"].append(8)
        first["instance_types"].append("future-accelerator.48xlarge")
        assert second["amounts"] == [1, 4]
        assert len(second["instance_types"]) == 67
        assert "future-accelerator.48xlarge" not in second["instance_types"]

    def test_unknown_subkey_warns_and_is_ignored(self, valid_cdk_context):
        loader = _loader(
            valid_cdk_context,
            {"enabled": True, "supportability": {"enabled": True, "typo": 1}},
        )
        cfg = loader.get_capacity_history_config()
        assert "typo" not in cfg["supportability"]
        assert any("supportability.typo" in warning for warning in loader.warnings)

    @pytest.mark.parametrize("retention_days", [1, 31, 90])
    def test_retention_boundaries_are_valid(self, valid_cdk_context, retention_days):
        cfg = _loader(
            valid_cdk_context,
            {
                "enabled": True,
                "supportability": {"enabled": True, "retention_days": retention_days},
            },
        ).get_capacity_history_config()
        assert cfg["supportability"]["retention_days"] == retention_days

    def test_retention_error_states_the_90_day_limit(self, valid_cdk_context):
        with pytest.raises(ConfigValidationError, match="from 1 to 90"):
            _loader(
                valid_cdk_context,
                {
                    "enabled": True,
                    "supportability": {"enabled": True, "retention_days": 91},
                },
            )

    @pytest.mark.parametrize(
        "supportability",
        [
            "yes",
            {"enabled": "yes"},
            {"home_region": "not-a-region"},
            {"home_region": "cn-north-1"},
            {"poll_interval_minutes": 29},
            {"poll_interval_minutes": True},
            {"amounts": []},
            {"amounts": [1, 1]},
            {"amounts": [0]},
            {"amounts": [1, 2, 3, 4, 5]},
            {"amounts": [True]},
            {"instance_types": []},
            {"instance_types": "g5.xlarge"},
            {"instance_types": [1]},
            {"instance_types": [""]},
            {"instance_types": ["g5.xlarge", "g5.xlarge"]},
            {"instance_types": [" g5.xlarge"]},
            {"instance_types": ["g5.xlarge "]},
            {"max_calls_per_hour": 0},
            {"max_calls_per_hour": 101},
            {"retention_days": 0},
            {"retention_days": 91},
        ],
    )
    def test_invalid_supportability_raises(self, valid_cdk_context, supportability):
        with pytest.raises(ConfigValidationError):
            _loader(
                valid_cdk_context,
                {"enabled": True, "supportability": supportability},
            )

    def test_explicit_null_supportability_raises(self, valid_cdk_context):
        # jsii drops None keys from an in-process cdk.App context, so exercise
        # the validator directly with the null a cdk.json file can carry.
        loader = _loader(valid_cdk_context)
        with pytest.raises(ConfigValidationError, match="must be an object"):
            loader._validate_supportability_config(
                {"enabled": True, "supportability": None}, {}, "us-east-2"
            )

    def test_explicit_null_instance_types_raises(self, valid_cdk_context):
        loader = _loader(valid_cdk_context)
        with pytest.raises(ConfigValidationError, match="instance_types"):
            loader._validate_supportability_config(
                {"enabled": True, "supportability": {"instance_types": None}},
                {},
                "us-east-2",
            )

    def test_enabled_requires_the_parent_block(self, valid_cdk_context):
        with pytest.raises(ConfigValidationError, match=r"requires historical\.enabled"):
            _loader(
                valid_cdk_context,
                {"enabled": False, "supportability": {"enabled": True}},
            )

    def test_enabled_is_commercial_partition_only(self, valid_cdk_context):
        context = dict(valid_cdk_context)
        context["deployment_regions"] = {
            "global": "cn-north-1",
            "api_gateway": "cn-north-1",
            "monitoring": "cn-north-1",
            "regional": [],
        }
        with pytest.raises(ConfigValidationError, match="commercial aws partition"):
            _loader(
                context,
                {"enabled": True, "supportability": {"enabled": True}},
            )

    def test_default_collection_scope_is_regional_only(self, valid_cdk_context):
        loader = _loader(valid_cdk_context)
        cfg = loader.get_capacity_history_config()
        regions = list(
            dict.fromkeys(
                [
                    *(cfg["enabled_regions"] or loader.get_regions()),
                    *cfg["additional_regions"],
                ]
            )
        )
        assert regions == ["us-east-1", "us-west-2"]
        assert "us-east-2" not in regions
