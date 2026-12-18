"""
CLI Configuration management for GCO.

Handles configuration loading, caching, and validation for the CLI.
Supports both file-based configuration and environment variables.

Configuration is loaded in this order (later sources override earlier):
1. Default values
2. cdk.json (if present in current directory)
3. ~/.gco/config.yaml or config.json
4. Environment variables (GCO_*)
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Collection
from dataclasses import dataclass, field
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import Any

import yaml

from gco.cdk_json_paths import enclosing_checkout_root, run_from_checkout_root

logger = logging.getLogger(__name__)

_project_root: Path | None = None
"""Directory holding cdk.json and ``.gco.yaml``/``.gco.json``; ``None`` is the working directory."""


def set_project_root(path: Path | None) -> None:
    """Read cdk.json and the project config file from ``path``, not the working directory.

    The CLI never calls this: it runs from the project directory. The MCP
    server calls it with the directory its ``gco`` children run from
    (``GCO_PROJECT_ROOT``, else the checkout), so tools and resources that
    use this module in-process read the same project, Regions and ECR
    namespace as those children. ``None`` restores the working directory.
    """
    global _project_root
    _project_root = path


def _project_dir() -> Path:
    return _project_root if _project_root is not None else Path.cwd()


def refuse_below_checkout_root() -> None:
    """Refuse to run in a directory below a GCO checkout's root that has no cdk.json.

    ``gco``'s group callback calls this before it reads any configuration,
    so every command refuses there before doing any work. In such a
    directory this module would read no cdk.json and fall back to the
    defaults, while the checkout's deployment is described one or more
    levels up. Raises :class:`cli.errors.GCOError` naming the checkout's
    root (:func:`gco.cdk_json_paths.enclosing_checkout_root`). Outside any
    checkout nothing is refused, and a directory named with
    :func:`set_project_root` is used as given. The callback does not call
    this for a command line that asks for a help page
    (:func:`cli.output.asks_for_help`), which reads no configuration.
    """
    if _project_root is not None:
        return
    directory = Path.cwd()
    root = enclosing_checkout_root(directory)
    if root is not None:
        # cli.errors imports this module (through cli.output), so not at the top.
        from .errors import GCOError

        raise GCOError(run_from_checkout_root(directory, root))


def project_cdk_json() -> Path:
    """The cdk.json this module reads: the project directory's (see :func:`set_project_root`).

    The path need not exist; a CLI run outside a checkout has none.
    """
    return _project_dir() / "cdk.json"


def _load_cdk_json() -> dict[str, Any]:
    """Load deployment_regions from cdk.json if present."""
    cdk_json_path = project_cdk_json()
    if cdk_json_path.exists():
        try:
            with open(cdk_json_path, encoding="utf-8") as f:
                data = json.load(f)
                result = data.get("context", {}).get("deployment_regions", {})
                if isinstance(result, dict):
                    return result
        except Exception as e:
            logger.debug("Failed to load cdk.json: %s", e)
    return {}


def _load_cdk_project_name() -> str | None:
    """Load ``context.project_name`` from cdk.json if present (#139).

    The CDK reads the deployment's identity from ``context.project_name``
    (see ``gco/config/config_loader.ConfigLoader.get_project_name``). The CLI
    must resolve the same value so it addresses the right project-scoped
    resources — otherwise a non-``gco`` deployment's stacks, EKS clusters, and
    DynamoDB tables are unreachable from the CLI.
    """
    cdk_json_path = project_cdk_json()
    if cdk_json_path.exists():
        try:
            with open(cdk_json_path, encoding="utf-8") as f:
                data = json.load(f)
                value = data.get("context", {}).get("project_name")
                if isinstance(value, str) and value:
                    return value
        except Exception as e:
            logger.debug("Failed to load project_name from cdk.json: %s", e)
    return None


def load_cdk_supportability_enabled() -> bool | None:
    """Return ``historical.supportability.enabled`` from cdk.json, or ``None``.

    ``None`` means the deployment's setting is unknown (no readable cdk.json or
    no ``historical`` block), so callers fall back to probing the table. When a
    ``historical`` block is present the collector is on only if both
    ``historical.enabled`` and ``historical.supportability.enabled`` are true,
    matching the shipped defaults (off unless explicitly enabled).
    """
    cdk_json_path = project_cdk_json()
    if not cdk_json_path.exists():
        return None
    try:
        with open(cdk_json_path, encoding="utf-8") as f:
            historical = json.load(f).get("context", {}).get("historical")
    except Exception as e:
        logger.debug("Failed to load historical from cdk.json: %s", e)
        return None
    if not isinstance(historical, dict):
        return None
    block = historical.get("supportability")
    supportability_on = isinstance(block, dict) and block.get("enabled") is True
    return historical.get("enabled") is True and supportability_on


def _load_cdk_tags() -> dict[str, Any]:
    """Load ``context.tags`` from cdk.json if present.

    app.py applies these tags to every stack, so they are what billing data
    carries (the ``Project`` tag the ``gco costs`` queries filter on).
    """
    cdk_json_path = project_cdk_json()
    if cdk_json_path.exists():
        try:
            with open(cdk_json_path, encoding="utf-8") as f:
                data = json.load(f)
                tags = data.get("context", {}).get("tags")
                if isinstance(tags, dict):
                    return tags
        except Exception as e:
            logger.debug("Failed to load tags from cdk.json: %s", e)
    return {}


#: The per-machine settings ``gco config-cmd init`` lists in its template.
#: project_name and the deployment Regions are not among them: each
#: checkout's cdk.json supplies those, and a value in the user config file
#: overrides the cdk.json of every checkout.
MACHINE_CONFIG_KEYS: tuple[str, ...] = (
    "default_region",
    "default_namespace",
    "output_format",
    "verbose",
    "use_regional_api",
    "cache_dir",
    "cache_ttl_seconds",
    "spot_price_history_days",
    "capacity_check_timeout",
    "efs_mount_path",
    "fsx_mount_path",
)

_CONFIG_TEMPLATE_HEADER = """\
# GCO CLI configuration, written by `gco config-cmd init`.
#
# Later sources win: built-in defaults, the cdk.json in the current
# directory (project_name and deployment_regions; the first regional
# entry is the default Region), this file, GCO_* environment variables,
# then the root options -r, -o, -v and --regional-api/--global-api.
# A key set here applies in every checkout and overrides its cdk.json,
# so leave project_name and the Regions to cdk.json.
# Uncomment a line to set it.
"""


def environment_settings() -> set[str]:
    """Names of the settings the ``GCO_*`` environment variables give."""
    return set(GCOConfig.from_env()._specified_fields)


@dataclass
class GCOConfig:
    """Configuration for GCO CLI."""

    # Project settings
    project_name: str = "gco"

    # AWS settings - defaults can be overridden by cdk.json or env vars
    default_region: str = "us-east-1"
    api_gateway_region: str = "us-east-2"
    global_region: str = "us-east-2"
    monitoring_region: str = "us-east-2"

    # Stack naming
    global_stack_name: str = "gco-global"
    api_gateway_stack_name: str = "gco-api-gateway"
    regional_stack_prefix: str = "gco"

    # Default namespace for namespaced workload resources
    default_namespace: str = "gco-jobs"

    # Capacity checking
    spot_price_history_days: int = 7
    capacity_check_timeout: int = 30

    # File system settings
    efs_mount_path: str = "/mnt/gco"
    fsx_mount_path: str = "/mnt/fsx"

    # Output settings
    output_format: str = "table"  # table, json, yaml
    verbose: bool = False

    # Cache settings
    cache_dir: str = field(default_factory=lambda: str(Path.home() / ".gco" / "cache"))
    cache_ttl_seconds: int = 300  # 5 minutes

    # API access mode
    use_regional_api: bool = False  # Use regional APIs for private access

    # Tracks fields explicitly supplied by a file/environment source so a
    # value equal to the dataclass default can still override an earlier source.
    _specified_fields: set[str] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self) -> None:
        # The stack names and regional prefix always derive from
        # project_name (#139) so a non-"gco" deployment addresses its own
        # stacks/clusters. get_config() re-applies this after merging the
        # cdk.json / file / env overrides.
        self._apply_project_scoped_names()

    def _apply_project_scoped_names(self) -> None:
        """Derive project-scoped stack names from ``project_name`` (#139).

        The global/api-gateway stack names and the regional-stack prefix are
        not independent knobs — they are always ``<project_name>-global``,
        ``<project_name>-api-gateway``, and ``<project_name>`` respectively, to
        match what the CDK deploys. For the default ``gco`` this yields the
        identical ``gco-*`` names.
        """
        self.global_stack_name = f"{self.project_name}-global"
        self.api_gateway_stack_name = f"{self.project_name}-api-gateway"
        self.regional_stack_prefix = self.project_name

    @classmethod
    def from_file(cls, config_path: str | None = None) -> GCOConfig:
        """Load configuration from a file, or defaults if no default file exists."""
        explicit_path = config_path is not None
        if config_path is None:
            default_paths = [
                _project_dir() / ".gco.yaml",
                _project_dir() / ".gco.json",
                Path.home() / ".gco" / "config.yaml",
                Path.home() / ".gco" / "config.json",
            ]
            config_path = next((str(path) for path in default_paths if path.exists()), None)

        if config_path is None:
            return cls()

        path = Path(config_path).expanduser()
        if not path.exists():
            if explicit_path:
                raise FileNotFoundError(f"Configuration file not found: {path}")
            return cls()

        with open(path, encoding="utf-8") as f:
            data = json.load(f) if path.suffix.lower() == ".json" else yaml.safe_load(f)

        # ``yaml.safe_load`` returns None for an empty document.
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError(f"Configuration file must contain a mapping: {path}")

        valid_fields = {
            item.name
            for item in dataclass_fields(cls)
            if item.init and not item.name.startswith("_")
        }
        values = {key: value for key, value in data.items() if key in valid_fields}
        config = cls(**values)
        config._specified_fields = set(values)
        return config

    @classmethod
    def from_env(cls) -> GCOConfig:
        """Load configuration from environment variables."""
        config = cls()

        env_mappings = {
            "GCO_PROJECT_NAME": "project_name",
            "GCO_DEFAULT_REGION": "default_region",
            "GCO_API_GATEWAY_REGION": "api_gateway_region",
            "GCO_GLOBAL_REGION": "global_region",
            "GCO_MONITORING_REGION": "monitoring_region",
            "GCO_DEFAULT_NAMESPACE": "default_namespace",
            "GCO_OUTPUT_FORMAT": "output_format",
            "GCO_VERBOSE": "verbose",
            "GCO_CACHE_DIR": "cache_dir",
            "GCO_REGIONAL_API": "use_regional_api",
        }

        for env_var, attr in env_mappings.items():
            value: Any = os.environ.get(env_var)
            if value is not None:
                if attr in {"verbose", "use_regional_api"}:
                    setattr(config, attr, value.lower() in ("true", "1", "yes"))
                else:
                    setattr(config, attr, value)
                config._specified_fields.add(attr)

        return config

    def to_dict(self) -> dict[str, Any]:
        """Convert configuration to dictionary."""
        return {
            "project_name": self.project_name,
            "default_region": self.default_region,
            "api_gateway_region": self.api_gateway_region,
            "global_region": self.global_region,
            "monitoring_region": self.monitoring_region,
            "global_stack_name": self.global_stack_name,
            "api_gateway_stack_name": self.api_gateway_stack_name,
            "regional_stack_prefix": self.regional_stack_prefix,
            "default_namespace": self.default_namespace,
            "spot_price_history_days": self.spot_price_history_days,
            "capacity_check_timeout": self.capacity_check_timeout,
            "efs_mount_path": self.efs_mount_path,
            "fsx_mount_path": self.fsx_mount_path,
            "output_format": self.output_format,
            "verbose": self.verbose,
            "cache_dir": self.cache_dir,
            "cache_ttl_seconds": self.cache_ttl_seconds,
            "use_regional_api": self.use_regional_api,
        }

    def save(self, config_path: str | None = None, *, keys: Collection[str] | None = None) -> None:
        """Save configuration to ``config_path`` (default ``~/.gco/config.yaml``).

        With ``keys``, only those settings are written as values, under a
        commented header and template of the other :data:`MACHINE_CONFIG_KEYS`
        with their built-in defaults; without it, every setting is written.
        Creates the parent directory when it is missing and leaves the file
        readable by its owner only.
        """
        path = (
            Path(config_path).expanduser()
            if config_path is not None
            else Path.home() / ".gco" / "config.yaml"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as f:
            # The creation mode does not apply to a file that already exists.
            os.chmod(path, 0o600)
            if keys is None:
                yaml.dump(self.to_dict(), f, default_flow_style=False)
            else:
                f.write(self._template(keys))

    def _template(self, keys: Collection[str]) -> str:
        """The header, ``keys`` as settings, then the rest of the template commented out."""
        values = self.to_dict()
        settings = {key: value for key, value in values.items() if key in keys}
        parts = [_CONFIG_TEMPLATE_HEADER, "\n"]
        if settings:
            parts += [yaml.safe_dump(settings, default_flow_style=False, sort_keys=False), "\n"]
        defaults = GCOConfig().to_dict()
        for key in MACHINE_CONFIG_KEYS:
            if key not in settings:
                line = yaml.safe_dump({key: defaults[key]}, default_flow_style=False)
                parts.append(f"# {line}")
        return "".join(parts)


def get_config(config_path: str | None = None) -> GCOConfig:
    """Get merged configuration from cdk.json, file, and environment.

    Configuration is loaded in this order (later sources override earlier):
    1. Default values
    2. cdk.json deployment regions and project name (if present)
    3. ``config_path`` when supplied, otherwise the first default config file
    4. Environment variables (GCO_*)
    """
    # Start with defaults
    config = GCOConfig()

    # cdk.json is the CDK's source of truth for project_name (#139). Load it
    # first so file/env can still override per the documented precedence.
    cdk_project = _load_cdk_project_name()
    if cdk_project:
        config.project_name = cdk_project

    # Load from cdk.json if present
    cdk_regions = _load_cdk_json()
    if cdk_regions:
        if "api_gateway" in cdk_regions:
            config.api_gateway_region = cdk_regions["api_gateway"]
        if "global" in cdk_regions:
            config.global_region = cdk_regions["global"]
        if "monitoring" in cdk_regions:
            config.monitoring_region = cdk_regions["monitoring"]
        if cdk_regions.get("regional"):
            config.default_region = cdk_regions["regional"][0]

    # Merge only fields explicitly supplied by real file/env loaders. For
    # callers/tests that construct a GCOConfig directly, retain the historical
    # non-default inference as a compatibility fallback.
    derived_fields = {"global_stack_name", "api_gateway_stack_name", "regional_stack_prefix"}
    mergeable_fields = [
        item.name
        for item in dataclass_fields(GCOConfig)
        if item.init and item.name not in derived_fields and not item.name.startswith("_")
    ]
    defaults = GCOConfig()

    def apply_overrides(source: GCOConfig) -> None:
        specified = set(source._specified_fields)
        if not specified:
            specified = {
                attr
                for attr in mergeable_fields
                if getattr(source, attr) != getattr(defaults, attr)
            }
        for attr in mergeable_fields:
            if attr in specified:
                setattr(config, attr, getattr(source, attr))

    apply_overrides(GCOConfig.from_file(config_path))
    apply_overrides(GCOConfig.from_env())

    # Stack names / regional prefix always track the final project_name (#139),
    # regardless of which source set it.
    config._apply_project_scoped_names()

    return config
