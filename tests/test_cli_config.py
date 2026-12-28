"""
Tests for cli/config.py.

Exercises the _load_cdk_json helper across its defensive branches
(missing file, invalid JSON, missing context key, non-dict
deployment_regions), GCOConfig.from_file for YAML and JSON with
tmp_path fixtures, GCOConfig.from_env for the GCO_* environment
variable surface, the save/to_dict round-trip, and the get_config
merge between file and env sources. Patches Path.cwd so cdk.json
discovery can be directed at tmp_path.
"""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from cli.config import (
    GCOConfig,
    _load_cdk_json,
    _load_cdk_project_name,
    get_config,
    load_cdk_supportability_enabled,
)


class TestLoadCdkJson:
    """Tests for _load_cdk_json function."""

    def test_returns_deployment_regions_from_cdk_json(self, tmp_path):
        """Should return deployment_regions from cdk.json context."""
        cdk_json = {
            "context": {
                "deployment_regions": {
                    "regional": ["us-east-1", "us-west-2"],
                    "api_gateway": "us-east-2",
                    "global": "us-east-2",
                }
            }
        }
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text(json.dumps(cdk_json))

        with patch("cli.config.Path.cwd", return_value=tmp_path):
            result = _load_cdk_json()
            assert result["regional"] == ["us-east-1", "us-west-2"]
            assert result["api_gateway"] == "us-east-2"

    def test_returns_empty_when_no_cdk_json(self, tmp_path):
        """Should return empty dict when cdk.json doesn't exist."""
        with patch("cli.config.Path.cwd", return_value=tmp_path):
            result = _load_cdk_json()
            assert result == {}

    def test_returns_empty_when_invalid_json(self, tmp_path):
        """Should return empty dict when cdk.json is invalid JSON."""
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text("not valid json{{{")

        with patch("cli.config.Path.cwd", return_value=tmp_path):
            result = _load_cdk_json()
            assert result == {}

    def test_returns_empty_when_no_context_key(self, tmp_path):
        """Should return empty dict when cdk.json has no context key."""
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text(json.dumps({"app": "python app.py"}))

        with patch("cli.config.Path.cwd", return_value=tmp_path):
            result = _load_cdk_json()
            assert result == {}

    def test_returns_empty_when_no_deployment_regions(self, tmp_path):
        """Should return empty dict when context has no deployment_regions."""
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text(json.dumps({"context": {"kubernetes_version": "1.31"}}))

        with patch("cli.config.Path.cwd", return_value=tmp_path):
            result = _load_cdk_json()
            assert result == {}

    def test_returns_empty_when_deployment_regions_is_not_dict(self, tmp_path):
        """Should return empty dict when deployment_regions is not a dict."""
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text(json.dumps({"context": {"deployment_regions": ["us-east-1"]}}))

        with patch("cli.config.Path.cwd", return_value=tmp_path):
            result = _load_cdk_json()
            assert result == {}


class TestGCOConfigFromFile:
    """Tests for GCOConfig.from_file."""

    def test_load_from_yaml_file(self, tmp_path):
        """Should load config from YAML file."""
        config_data = {
            "default_region": "eu-west-1",
            "output_format": "json",
            "verbose": True,
        }
        config_path = tmp_path / "config.yaml"
        config_path.write_text(yaml.dump(config_data))

        config = GCOConfig.from_file(str(config_path))
        assert config.default_region == "eu-west-1"
        assert config.output_format == "json"
        assert config.verbose is True

    def test_load_from_json_file(self, tmp_path):
        """Should load config from JSON file."""
        config_data = {
            "default_region": "ap-northeast-1",
            "project_name": "my-gco",
        }
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config_data))

        config = GCOConfig.from_file(str(config_path))
        assert config.default_region == "ap-northeast-1"
        assert config.project_name == "my-gco"

    def test_returns_defaults_when_no_file(self):
        """Should return default config when no file exists."""
        with patch("cli.config.Path.cwd", return_value=Path("/nonexistent")):
            config = GCOConfig.from_file()
            assert config.default_region == "us-east-1"
            assert config.project_name == "gco"

    def test_explicit_missing_path_raises(self, tmp_path):
        """An explicit typo must not silently fall back to defaults."""
        missing = tmp_path / "missing.yaml"
        with pytest.raises(FileNotFoundError, match="Configuration file not found"):
            GCOConfig.from_file(str(missing))

    def test_empty_yaml_uses_dataclass_defaults(self, tmp_path):
        config_path = tmp_path / "empty.yaml"
        config_path.write_text("")

        config = GCOConfig.from_file(str(config_path))

        assert config.default_region == "us-east-1"
        assert config.cache_dir.endswith(".gco/cache")

    def test_non_mapping_yaml_document_is_rejected(self, tmp_path):
        """A YAML file whose top-level document is a list, not a mapping, must
        fail loudly rather than silently coercing into an empty config."""
        config_path = tmp_path / "list.yaml"
        config_path.write_text(yaml.safe_dump(["not", "a", "mapping"]))

        with pytest.raises(ValueError, match="must contain a mapping"):
            GCOConfig.from_file(str(config_path))

    def test_loads_default_factory_fields(self, tmp_path):
        config_path = tmp_path / "config.yaml"
        config_path.write_text(yaml.safe_dump({"cache_dir": str(tmp_path / "cache")}))

        config = GCOConfig.from_file(str(config_path))

        assert config.cache_dir == str(tmp_path / "cache")

    def test_ignores_unknown_keys(self, tmp_path):
        """Should ignore unknown keys in config file."""
        config_data = {
            "default_region": "us-west-2",
            "unknown_key": "should be ignored",
        }
        config_path = tmp_path / "config.yaml"
        config_path.write_text(yaml.dump(config_data))

        config = GCOConfig.from_file(str(config_path))
        assert config.default_region == "us-west-2"
        assert not hasattr(config, "unknown_key")


class TestGCOConfigFromEnv:
    """Tests for GCOConfig.from_env."""

    def test_loads_region_from_env(self):
        """Should load default_region from GCO_DEFAULT_REGION."""
        with patch.dict(os.environ, {"GCO_DEFAULT_REGION": "sa-east-1"}):
            config = GCOConfig.from_env()
            assert config.default_region == "sa-east-1"

    def test_loads_verbose_true(self):
        """Should parse verbose=true from env."""
        with patch.dict(os.environ, {"GCO_VERBOSE": "true"}):
            config = GCOConfig.from_env()
            assert config.verbose is True

    def test_loads_verbose_yes(self):
        """Should parse verbose=yes from env."""
        with patch.dict(os.environ, {"GCO_VERBOSE": "yes"}):
            config = GCOConfig.from_env()
            assert config.verbose is True

    def test_loads_verbose_1(self):
        """Should parse verbose=1 from env."""
        with patch.dict(os.environ, {"GCO_VERBOSE": "1"}):
            config = GCOConfig.from_env()
            assert config.verbose is True

    def test_verbose_false_for_other_values(self):
        """Should set verbose=False for non-truthy values."""
        with patch.dict(os.environ, {"GCO_VERBOSE": "no"}):
            config = GCOConfig.from_env()
            assert config.verbose is False

    def test_loads_regional_api_mode(self):
        with patch.dict(os.environ, {"GCO_REGIONAL_API": "true"}, clear=True):
            config = GCOConfig.from_env()
        assert config.use_regional_api is True

    def test_loads_multiple_env_vars(self):
        """Should load multiple env vars at once."""
        env = {
            "GCO_PROJECT_NAME": "custom-gco",
            "GCO_OUTPUT_FORMAT": "yaml",
            "GCO_GLOBAL_REGION": "eu-west-1",
        }
        with patch.dict(os.environ, env):
            config = GCOConfig.from_env()
            assert config.project_name == "custom-gco"
            assert config.output_format == "yaml"
            assert config.global_region == "eu-west-1"


class TestGCOConfigSave:
    """Tests for GCOConfig.save."""

    def test_save_to_yaml(self, tmp_path):
        """Should save config to YAML file."""
        config = GCOConfig(default_region="eu-central-1", verbose=True)
        config_path = str(tmp_path / "config.yaml")
        config.save(config_path)

        with open(config_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)

        assert data["default_region"] == "eu-central-1"
        assert data["verbose"] is True

    def test_save_creates_directory(self, tmp_path):
        """save() created ~/.gco only when no path was passed, so an explicit
        path in a missing directory raised FileNotFoundError."""
        config = GCOConfig()
        config_path = tmp_path / "subdir" / "config.yaml"

        config.save(str(config_path))

        assert config_path.is_file()

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
    def test_save_writes_an_owner_only_file(self, tmp_path):
        config_path = tmp_path / "config.yaml"
        config_path.write_text("old: value\n")
        config_path.chmod(0o644)

        GCOConfig().save(str(config_path))

        assert config_path.stat().st_mode & 0o777 == 0o600
        assert "old" not in config_path.read_text()

    def test_config_init_on_a_fresh_home(self, tmp_path, monkeypatch):
        """`gco config-cmd init` is often the first command a new user runs; it
        crashed with FileNotFoundError when ~/.gco did not exist yet."""
        from click.testing import CliRunner

        from cli.main import cli

        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.chdir(tmp_path)

        result = CliRunner().invoke(cli, ["config-cmd", "init"])

        assert result.exit_code == 0, result.output
        config_path = home / ".gco" / "config.yaml"
        assert config_path.is_file()
        assert f"Configuration saved to {config_path}" in result.output

    def test_round_trip(self, tmp_path):
        """Config should survive save/load round-trip."""
        original = GCOConfig(
            default_region="ap-southeast-2",
            project_name="test-gco",
            output_format="json",
            verbose=True,
        )
        config_path = str(tmp_path / "config.yaml")
        original.save(config_path)

        loaded = GCOConfig.from_file(config_path)
        assert loaded.default_region == "ap-southeast-2"
        assert loaded.project_name == "test-gco"
        assert loaded.output_format == "json"
        assert loaded.verbose is True


def _checkout(root: Path, project: str, regional: list[str], global_region: str) -> Path:
    root.mkdir(parents=True)
    (root / "cdk.json").write_text(
        json.dumps(
            {
                "context": {
                    "project_name": project,
                    "deployment_regions": {
                        "global": global_region,
                        "api_gateway": global_region,
                        "monitoring": global_region,
                        "regional": regional,
                    },
                }
            }
        )
    )
    return root


class TestConfigInitWritesOnlyWhatTheUserSet:
    """`config-cmd init` wrote the fully merged config, including project_name
    and every Region read from the cdk.json where it ran. A config-file value
    counts as explicitly set, so that snapshot then overrode the cdk.json of
    every other checkout."""

    @pytest.fixture
    def home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        for variable in (
            "GCO_PROJECT_NAME",
            "GCO_DEFAULT_REGION",
            "GCO_API_GATEWAY_REGION",
            "GCO_GLOBAL_REGION",
            "GCO_MONITORING_REGION",
            "GCO_DEFAULT_NAMESPACE",
            "GCO_OUTPUT_FORMAT",
            "GCO_VERBOSE",
            "GCO_CACHE_DIR",
            "GCO_REGIONAL_API",
        ):
            monkeypatch.delenv(variable, raising=False)
        return home

    @staticmethod
    def _init(*args):
        from click.testing import CliRunner

        from cli.main import cli

        result = CliRunner().invoke(cli, [*args, "config-cmd", "init", "--force"])
        assert result.exit_code == 0, result.output
        return result

    def test_another_checkout_keeps_its_own_project_and_regions(self, home, tmp_path, monkeypatch):
        monkeypatch.chdir(_checkout(tmp_path / "alpha", "alpha", ["eu-west-1"], "eu-west-2"))
        self._init()

        monkeypatch.chdir(_checkout(tmp_path / "beta", "beta", ["ap-south-1"], "ap-southeast-1"))
        config = get_config()

        assert config.project_name == "beta"
        assert config.default_region == "ap-south-1"
        assert config.global_region == "ap-southeast-1"
        assert config.global_stack_name == "beta-global"

    def test_with_nothing_given_the_file_sets_nothing(self, home, tmp_path, monkeypatch):
        monkeypatch.chdir(_checkout(tmp_path / "alpha", "alpha", ["eu-west-1"], "eu-west-2"))
        self._init()

        text = (home / ".gco" / "config.yaml").read_text()
        assert yaml.safe_load(text) is None
        # A commented template of the per-machine settings, without the project.
        assert "# output_format: table\n" in text
        assert "# default_namespace: gco-jobs\n" in text
        assert "project_name" not in text.split("Uncomment", 1)[1]
        assert "alpha" not in text and "eu-west-2" not in text
        assert "GCO_* environment variables" in text

    def test_settings_given_to_the_invocation_are_written(self, home, tmp_path, monkeypatch):
        monkeypatch.chdir(_checkout(tmp_path / "alpha", "alpha", ["eu-west-1"], "eu-west-2"))
        monkeypatch.setenv("GCO_DEFAULT_NAMESPACE", "ml-jobs")
        # Project-level settings stay out of the file even when given.
        monkeypatch.setenv("GCO_PROJECT_NAME", "gamma")
        monkeypatch.setenv("GCO_GLOBAL_REGION", "us-west-1")

        self._init("-r", "eu-west-3", "--regional-api")

        settings = yaml.safe_load((home / ".gco" / "config.yaml").read_text())
        assert settings == {
            "default_region": "eu-west-3",
            "default_namespace": "ml-jobs",
            "use_regional_api": True,
        }

    def test_force_replaces_an_old_snapshot(self, home, tmp_path, monkeypatch):
        config_dir = home / ".gco"
        config_dir.mkdir()
        (config_dir / "config.yaml").write_text(
            yaml.safe_dump({"project_name": "alpha", "global_region": "eu-west-2"})
        )
        monkeypatch.chdir(_checkout(tmp_path / "beta", "beta", ["ap-south-1"], "ap-southeast-1"))
        assert get_config().project_name == "alpha"

        self._init()

        assert get_config().project_name == "beta"

    def test_save_without_keys_still_writes_every_setting(self, tmp_path):
        config_path = tmp_path / "config.yaml"
        GCOConfig(project_name="saved").save(str(config_path))

        data = yaml.safe_load(config_path.read_text())
        assert data == GCOConfig(project_name="saved").to_dict()


class TestGCOConfigToDict:
    """Tests for GCOConfig.to_dict."""

    def test_contains_all_expected_keys(self):
        """to_dict should contain all configuration keys."""
        config = GCOConfig()
        d = config.to_dict()

        expected_keys = {
            "project_name",
            "default_region",
            "api_gateway_region",
            "global_region",
            "monitoring_region",
            "global_stack_name",
            "api_gateway_stack_name",
            "regional_stack_prefix",
            "default_namespace",
            "spot_price_history_days",
            "capacity_check_timeout",
            "efs_mount_path",
            "fsx_mount_path",
            "output_format",
            "verbose",
            "cache_dir",
            "cache_ttl_seconds",
            "use_regional_api",
        }
        assert set(d.keys()) == expected_keys

    def test_values_match_config(self):
        """to_dict values should match config attributes."""
        config = GCOConfig(default_region="eu-west-1", verbose=True)
        d = config.to_dict()
        assert d["default_region"] == "eu-west-1"
        assert d["verbose"] is True


class TestGetConfig:
    """Tests for get_config merge behavior."""

    def test_cdk_json_overrides_defaults(self, tmp_path):
        """cdk.json values should override defaults."""
        cdk_json = {
            "context": {
                "deployment_regions": {
                    "regional": ["eu-west-1"],
                    "api_gateway": "eu-west-2",
                    "global": "eu-west-2",
                    "monitoring": "eu-west-2",
                }
            }
        }
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text(json.dumps(cdk_json))

        with (
            patch("cli.config.Path.cwd", return_value=tmp_path),
            patch("cli.config.GCOConfig.from_file", return_value=GCOConfig()),
            patch("cli.config.GCOConfig.from_env", return_value=GCOConfig()),
        ):
            config = get_config()
            assert config.default_region == "eu-west-1"
            assert config.api_gateway_region == "eu-west-2"

    def test_env_overrides_cdk_json(self, tmp_path):
        """Environment variables should override cdk.json values."""
        cdk_json = {
            "context": {
                "deployment_regions": {
                    "regional": ["eu-west-1"],
                    "api_gateway": "eu-west-2",
                }
            }
        }
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text(json.dumps(cdk_json))

        env_config = GCOConfig(default_region="ap-southeast-1")

        with (
            patch("cli.config.Path.cwd", return_value=tmp_path),
            patch("cli.config.GCOConfig.from_file", return_value=GCOConfig()),
            patch("cli.config.GCOConfig.from_env", return_value=env_config),
        ):
            config = get_config()
            assert config.default_region == "ap-southeast-1"

    def test_file_explicit_default_and_regional_mode_override_cdk(self, tmp_path):
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text(
            json.dumps(
                {
                    "context": {
                        "deployment_regions": {
                            "regional": ["eu-west-1"],
                            "api_gateway": "eu-west-2",
                        }
                    }
                }
            )
        )
        (tmp_path / ".gco.yaml").write_text(
            yaml.safe_dump(
                {
                    "default_region": "us-east-1",
                    "use_regional_api": True,
                }
            )
        )

        with (
            patch("cli.config.Path.cwd", return_value=tmp_path),
            patch("cli.config.GCOConfig.from_env", return_value=GCOConfig()),
        ):
            config = get_config()

        assert config.default_region == "us-east-1"
        assert config.use_regional_api is True


class TestProjectScopedNames:
    """#139: stack names and the regional prefix derive from project_name.

    The default ``gco`` project renders byte-identical to the pre-#139 hard
    coded names; a non-``gco`` project addresses its own stacks/clusters.
    """

    def test_default_project_is_byte_identical(self):
        config = GCOConfig()
        assert config.global_stack_name == "gco-global"
        assert config.api_gateway_stack_name == "gco-api-gateway"
        assert config.regional_stack_prefix == "gco"

    def test_non_gco_project_derives_stack_names(self):
        config = GCOConfig(project_name="acme")
        assert config.global_stack_name == "acme-global"
        assert config.api_gateway_stack_name == "acme-api-gateway"
        assert config.regional_stack_prefix == "acme"

    def test_load_cdk_project_name_from_context(self, tmp_path):
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text(json.dumps({"context": {"project_name": "acme"}}))
        with patch("cli.config.Path.cwd", return_value=tmp_path):
            assert _load_cdk_project_name() == "acme"

    def test_load_cdk_project_name_absent_returns_none(self, tmp_path):
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text(json.dumps({"context": {"deployment_regions": {}}}))
        with patch("cli.config.Path.cwd", return_value=tmp_path):
            assert _load_cdk_project_name() is None

    @pytest.mark.parametrize(
        ("historical", "expected"),
        [
            (None, None),
            ("not-a-block", None),
            ({"enabled": True}, False),
            ({"enabled": True, "supportability": None}, False),
            ({"enabled": True, "supportability": {"enabled": False}}, False),
            ({"enabled": True, "supportability": {"enabled": True}}, True),
            ({"enabled": False, "supportability": {"enabled": True}}, False),
        ],
    )
    def test_load_cdk_supportability_enabled(self, tmp_path, historical, expected):
        context = {} if historical is None else {"historical": historical}
        (tmp_path / "cdk.json").write_text(json.dumps({"context": context}))
        with patch("cli.config.Path.cwd", return_value=tmp_path):
            assert load_cdk_supportability_enabled() is expected

    def test_load_cdk_supportability_enabled_without_or_with_bad_cdk_json(self, tmp_path):
        with patch("cli.config.Path.cwd", return_value=tmp_path):
            assert load_cdk_supportability_enabled() is None
            (tmp_path / "cdk.json").write_text("{not json")
            assert load_cdk_supportability_enabled() is None

    def test_get_config_loads_and_derives_from_cdk_json(self, tmp_path, monkeypatch):
        # Isolate from any ambient GCO_* env so cdk.json is the source of truth.
        for var in ("GCO_PROJECT_NAME",):
            monkeypatch.delenv(var, raising=False)
        cdk_path = tmp_path / "cdk.json"
        cdk_path.write_text(json.dumps({"context": {"project_name": "acme"}}))
        with patch("cli.config.Path.cwd", return_value=tmp_path):
            config = get_config()
        assert config.project_name == "acme"
        assert config.global_stack_name == "acme-global"
        assert config.api_gateway_stack_name == "acme-api-gateway"
        assert config.regional_stack_prefix == "acme"

    def test_get_config_env_project_name_overrides_and_derives(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GCO_PROJECT_NAME", "acme")
        # Empty tmp_path (no cdk.json) so only the env var drives project_name.
        with patch("cli.config.Path.cwd", return_value=tmp_path):
            config = get_config()
        assert config.project_name == "acme"
        assert config.global_stack_name == "acme-global"
        assert config.api_gateway_stack_name == "acme-api-gateway"


class TestSetProjectRoot:
    """``set_project_root`` points cdk.json and project config discovery elsewhere.

    The MCP server's in-process tools build this configuration in a process
    whose working directory is not the project; without the setter they read
    project ``gco`` and the default Regions.
    """

    @pytest.fixture(autouse=True)
    def _reset(self):
        from cli import config as config_module

        yield
        config_module.set_project_root(None)

    def test_cdk_json_and_project_file_come_from_the_configured_root(self, tmp_path):
        from cli import config as config_module

        project = tmp_path / "acme-checkout"
        project.mkdir()
        (project / "cdk.json").write_text(
            json.dumps(
                {
                    "context": {
                        "project_name": "acme",
                        "deployment_regions": {"global": "eu-west-1", "regional": ["eu-west-1"]},
                    }
                }
            )
        )
        (project / ".gco.yaml").write_text("default_namespace: acme-jobs\n")
        elsewhere = tmp_path / "server-cwd"
        elsewhere.mkdir()

        with (
            patch("cli.config.Path.cwd", return_value=elsewhere),
            patch("cli.config.Path.home", return_value=tmp_path / "home"),
            patch.dict(os.environ, {}, clear=False),
        ):
            for name in ("GCO_PROJECT_NAME", "GCO_GLOBAL_REGION", "GCO_DEFAULT_NAMESPACE"):
                os.environ.pop(name, None)
            assert get_config().project_name == "gco"

            config_module.set_project_root(project)
            config = get_config()
            assert (config.project_name, config.global_region) == ("acme", "eu-west-1")
            assert config.default_region == "eu-west-1"
            assert config.default_namespace == "acme-jobs"
            assert config.global_stack_name == "acme-global"
            assert _load_cdk_json()["regional"] == ["eu-west-1"]
            assert _load_cdk_project_name() == "acme"

            config_module.set_project_root(None)
            assert get_config().project_name == "gco"
            assert _load_cdk_json() == {}
