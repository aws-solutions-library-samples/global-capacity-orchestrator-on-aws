"""Autopilot: launch a configured Claude Code, Codex, or OpenCode session against GCO.

``gco autopilot`` defaults to Claude Code for backward compatibility and can
select Codex with ``--engine codex`` (``GCO_AUTOPILOT_ENGINE=codex``) or
OpenCode with ``--engine opencode`` (``GCO_AUTOPILOT_ENGINE=opencode``). All
three engines use the caller's AWS credentials, GCO's canonical Bedrock
defaults, the GCO MCP server, and the recommended companion MCP servers.
Claude Code keeps its generated JSON config plus ``--strict-mcp-config``
behavior. Codex uses a generated TOML config and skills inside GCO's isolated
``~/.gco/autopilot/codex`` home, leaving personal ``~/.codex`` state alone.
OpenCode reads a generated ``opencode.json`` under ``~/.gco/autopilot/opencode``
through ``OPENCODE_CONFIG`` with project-level configuration disabled, so the
launch plan wins over any per-repository ``opencode.json``.

None of the CLIs is baked into the development container. Autopilot detects
the selected engine's binary and offers to install its exact npm pin lazily.

Scanner contract (``.github/scripts/lib_dependency_scan.py``):

* ``extract_claude_code_pin``, ``extract_codex_pin``, and
  ``extract_opencode_pin`` read :data:`CLAUDE_CODE_VERSION`,
  :data:`CODEX_VERSION`, and :data:`OPENCODE_VERSION` from this file with
  regexes — keep all three as single-line, double-quoted assignments.
* ``extract_companion_mcp_packages`` pairs the ``registry=`` / ``package=``
  keywords inside each ``CompanionServer(`` block — keep those two fields
  on their own lines when editing the registry below. A remote companion
  (``url=``) has no package, so the scan does not list it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from gco.bedrock import (
    INFERENCE_PROFILE_GEO_PREFIX_RE,
    get_default_claude_code_model_id,
    get_default_codex_model_id,
    get_default_codex_reasoning_effort,
    get_default_opencode_model_id,
)

from . import __version__

#: Exact Claude Code release installed by ``gco autopilot`` when the
#: ``claude`` binary is absent. Pinned (never ``latest``) so installs are
#: reproducible; the monthly deps-scan reports drift against npm.
CLAUDE_CODE_VERSION = "2.1.355"

#: npm package that ships the ``claude`` binary.
CLAUDE_CODE_PACKAGE = "@anthropic-ai/claude-code"

#: Exact Codex CLI release installed by the Codex engine.
#: Keep this literal assignment scanner-friendly like CLAUDE_CODE_VERSION.
CODEX_VERSION = "0.179.0"

#: npm package that ships the ``codex`` binary.
CODEX_PACKAGE = "@openai/codex"

#: Built-in Codex provider that signs Bedrock Runtime requests and supports
#: geographic/global cross-Region inference profile IDs.
CODEX_BEDROCK_PROVIDER = "amazon-bedrock-runtime"

#: Parallel npx/uvx startup can include a first-use package download. Codex's
#: generated config gives every curated MCP server one bounded minute.
CODEX_MCP_STARTUP_TIMEOUT_SECONDS = 60.0

#: Exact OpenCode CLI release installed by the OpenCode engine.
#: Keep this literal assignment scanner-friendly like CLAUDE_CODE_VERSION.
OPENCODE_VERSION = "1.19.6"

#: npm package that ships the ``opencode`` binary.
OPENCODE_PACKAGE = "opencode-ai"

#: OpenCode's built-in Amazon Bedrock provider id. Model selectors take the
#: ``provider/model`` form, so every Bedrock id is prefixed with this value.
OPENCODE_BEDROCK_PROVIDER = "amazon-bedrock"

#: OpenCode's per-server MCP request timeout is expressed in milliseconds and
#: defaults to five seconds — too short for a first-use ``uvx``/``npx``
#: download. Give every curated server the same bounded minute Codex gets.
OPENCODE_MCP_TIMEOUT_MS = 60_000

#: Engine override environment variable; Claude Code remains the compatibility default.
_ENGINE_ENV = "GCO_AUTOPILOT_ENGINE"
_CODEX_MODEL_ENV = "GCO_AUTOPILOT_CODEX_MODEL"
_OPENCODE_MODEL_ENV = "GCO_AUTOPILOT_OPENCODE_MODEL"


class AutopilotEngine(StrEnum):
    """Interactive agent runtimes supported by ``gco autopilot``."""

    CLAUDE_CODE = "claude-code"
    CODEX = "codex"
    OPENCODE = "opencode"


def resolve_engine(explicit: str | AutopilotEngine | None) -> AutopilotEngine:
    """Resolve engine flag > environment > backward-compatible Claude default."""
    if explicit is not None:
        raw: str | AutopilotEngine = explicit
    elif _ENGINE_ENV in os.environ:
        raw = os.environ[_ENGINE_ENV]
    else:
        return AutopilotEngine.CLAUDE_CODE
    if isinstance(raw, AutopilotEngine):
        return raw
    candidate = str(raw).strip().lower()
    try:
        return AutopilotEngine(candidate)
    except ValueError as exc:
        supported = ", ".join(engine.value for engine in AutopilotEngine)
        raise ValueError(f"Unknown autopilot engine {raw!r}. Choose one of: {supported}.") from exc


#: Where the generated session MCP config lands. Regenerated on every
#: launch, so hand edits do not survive — persistent customization belongs
#: in your own MCP config (see gco_mcp/README.md).
_CONFIG_DIR_ENV = "GCO_AUTOPILOT_CONFIG_DIR"
_DEFAULT_CONFIG_DIR = Path.home() / ".gco" / "autopilot"
_CONFIG_FILENAME = "mcp.json"
_CODEX_HOME_DIRNAME = "codex"
_CODEX_CONFIG_FILENAME = "config.toml"
_CODEX_SKILLS_DIRNAME = "skills"
_OPENCODE_HOME_DIRNAME = "opencode"
_OPENCODE_CONFIG_FILENAME = "opencode.json"

#: JSON schema OpenCode publishes for ``opencode.json``; emitted so editors
#: validate the generated file and so OpenCode never rewrites it.
_OPENCODE_CONFIG_SCHEMA = "https://opencode.ai/config.json"

#: AWS named profile the generated OpenCode config pins when the environment
#: carries no credential source at all. OpenCode's Bedrock loader only
#: enables the provider when it sees a profile (config or ``AWS_PROFILE``),
#: static keys, a bearer token, web-identity, or container credentials, so a
#: plain ``~/.aws/credentials`` ``[default]`` user (or an EC2 instance role
#: with an empty environment) would otherwise have no Bedrock provider at
#: all. ``default`` is what the SDK resolves anyway when nothing is set.
_OPENCODE_DEFAULT_AWS_PROFILE = "default"

#: Environment variables OpenCode's Bedrock loader already treats as a
#: credential source. When any is present the config must NOT name a
#: profile: an explicit profile makes the AWS SDK's default chain skip
#: ``fromEnv`` entirely ("AWS_PROFILE is set, skipping fromEnv provider"),
#: which would silently discard exported static keys and, worse, fall back
#: to a ``[default]`` profile that may be a different identity.
_OPENCODE_AWS_CREDENTIAL_SOURCE_ENV: tuple[str, ...] = (
    "AWS_PROFILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
)

#: Bedrock model lines OpenCode's models.dev catalog does not list yet. The
#: generated config declares the selected model so OpenCode can load it (an
#: undeclared, uncatalogued model is a hard ``ModelNotFoundError``), and a
#: card here lets OpenCode size context compaction and report cost. Keys are
#: geography-stripped inference-profile ids, matching the allowlist discipline
#: in :mod:`gco.bedrock`; values follow OpenCode's config model schema. An
#: entry overrides the catalog field by field, so retire it once models.dev
#: lists the line: Kimi K3's card was retired when models.dev catalogued all
#: three of its Bedrock profiles (``global.``, ``us.``, ``in.``) with the
#: per-geography prices the Bedrock model card documents, which the GCO card
#: had overridden with the Global price.
_OPENCODE_BEDROCK_MODEL_METADATA: dict[str, dict[str, object]] = {}
#: Model override environment variable (the ``--model`` flag wins over it).
_MODEL_ENV = "GCO_AUTOPILOT_MODEL"

#: Optional Bedrock model for Claude Code's background/fast tasks. Left
#: unset by default: the right haiku-class profile depends on what the
#: account has enabled, and Claude Code degrades gracefully without it.
_SMALL_FAST_MODEL_ENV = "GCO_AUTOPILOT_SMALL_FAST_MODEL"

#: Placeholder in companion ``args`` replaced with the launch directory.
_WORKSPACE_PLACEHOLDER = "{workspace}"

#: Colon-separated plugin dirs/zips always loaded into autopilot sessions
#: (merged with per-launch ``--plugin`` flags).
_PLUGIN_DIRS_ENV = "GCO_AUTOPILOT_PLUGIN_DIRS"

#: Name of the synthetic session plugin that packages loose ``--skills`` /
#: ``--agents`` directories so Claude Code can load them.
_IMPORTS_PLUGIN_NAME = "gco-autopilot-imports"

#: Read-only command allowlist for the shell companion. Deliberately tight —
#: no ``rm``, no ``git`` — matching the guidance in gco_mcp/README.md.
_SHELL_ALLOW_COMMANDS = "ls,cat,pwd,grep,wc,touch,find"


@dataclass(frozen=True)
class CompanionServer:
    """One recommended companion MCP server from ``gco_mcp/README.md``.

    A local companion sets ``registry`` + ``package`` (the ``npm`` or
    ``pypi`` distribution the deps-scan liveness check resolves) and the
    stdio launch recipe ``command`` + ``args`` + ``env``. A remote companion
    sets only ``url``, a Streamable HTTP endpoint every engine connects to
    natively, so nothing is downloaded or run locally.
    """

    name: str
    registry: str = ""
    package: str = ""
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    url: str = ""

    def __post_init__(self) -> None:
        if bool(self.url) == bool(self.command):
            raise ValueError(f"companion {self.name!r} needs exactly one of command or url")


#: The companion MCP servers wired into every autopilot session, one entry
#: per row of the "Recommended Companion MCP Servers" tables in
#: ``gco_mcp/README.md``. ``tests/test_cli_autopilot.py`` enforces that the
#: two stay in lockstep, and the monthly deps-scan verifies each package is
#: still published (and not deprecated/yanked) on its registry.
#:
#: The EKS server is configured read-only on purpose: an auto-generated
#: agent session should not silently hold cluster write access. Add
#: ``--allow-write`` / ``--allow-sensitive-data-access`` in your own MCP
#: config if you want the mutating tools.
COMPANION_MCP_SERVERS: tuple[CompanionServer, ...] = (
    CompanionServer(
        name="aws-docs",
        registry="pypi",
        package="awslabs.aws-documentation-mcp-server",
        command="uvx",
        args=("awslabs.aws-documentation-mcp-server@latest",),
        env={"FASTMCP_LOG_LEVEL": "ERROR"},
    ),
    CompanionServer(
        name="aws-pricing",
        registry="pypi",
        package="awslabs.aws-pricing-mcp-server",
        command="uvx",
        args=("awslabs.aws-pricing-mcp-server@latest",),
        env={"FASTMCP_LOG_LEVEL": "ERROR"},
    ),
    CompanionServer(
        name="eks",
        registry="pypi",
        package="awslabs.eks-mcp-server",
        command="uvx",
        args=("awslabs.eks-mcp-server@latest",),
        env={"FASTMCP_LOG_LEVEL": "ERROR"},
    ),
    CompanionServer(
        name="filesystem",
        registry="npm",
        package="@modelcontextprotocol/server-filesystem",
        command="npx",
        args=("-y", "@modelcontextprotocol/server-filesystem", _WORKSPACE_PLACEHOLDER),
    ),
    CompanionServer(
        name="ddg-search",
        registry="pypi",
        package="duckduckgo-mcp-server",
        command="uvx",
        args=("duckduckgo-mcp-server",),
    ),
    CompanionServer(
        name="deepwiki",
        url="https://mcp.deepwiki.com/mcp",
    ),
    CompanionServer(
        name="playwright",
        registry="npm",
        package="@playwright/mcp",
        command="npx",
        args=("-y", "@playwright/mcp@latest"),
    ),
    CompanionServer(
        name="sequential-thinking",
        registry="npm",
        package="@modelcontextprotocol/server-sequential-thinking",
        command="npx",
        args=("-y", "@modelcontextprotocol/server-sequential-thinking"),
    ),
    CompanionServer(
        name="inner-monologue",
        registry="npm",
        package="inner-monologue-mcp",
        command="npx",
        args=("-y", "inner-monologue-mcp"),
    ),
    CompanionServer(
        name="memory",
        registry="npm",
        package="@modelcontextprotocol/server-memory",
        command="npx",
        args=("-y", "@modelcontextprotocol/server-memory"),
    ),
    CompanionServer(
        name="mcp-tasks",
        registry="npm",
        package="mcp-tasks",
        command="npx",
        args=("-y", "mcp-tasks"),
    ),
    CompanionServer(
        name="shell",
        registry="pypi",
        package="mcp-shell-server",
        command="uvx",
        args=("mcp-shell-server",),
        env={"ALLOW_COMMANDS": _SHELL_ALLOW_COMMANDS},
    ),
)


def _source_checkout_root(candidate: Path | None = None) -> Path | None:
    """Return the GCO checkout root when autopilot runs from source.

    Mirrors the marker discipline in :mod:`gco.bedrock`: only the checkout
    that owns *this* file counts (``candidate`` exists for tests) — the
    current working directory is deliberately ignored so an unrelated
    project cannot redirect which MCP server code the session runs.
    """
    root = candidate if candidate is not None else Path(__file__).resolve().parent.parent
    markers = (root / "app.py", root / "pyproject.toml", root / "gco_mcp" / "run_mcp.py")
    if all(marker.is_file() for marker in markers):
        return root
    return None


#: Every feature flag the GCO MCP server understands: the umbrella flag
#: first (a perfectly reasonable thing to pass to ``--enable``), then the
#: per-tool flags. This mirrors ``gco_mcp/feature_flags.py`` rather than
#: importing it — the CLI must not depend on the MCP package at runtime.
#: ``tests/test_cli_autopilot.py`` holds the two registries in lockstep, so
#: drift fails the PR that introduces it.
_KNOWN_GCO_MCP_FLAGS: tuple[str, ...] = (
    "GCO_ENABLE_ALL_TOOLS",
    "GCO_ENABLE_CAPACITY_PURCHASE",
    "GCO_ENABLE_MODEL_UPLOAD",
    "GCO_ENABLE_IMAGE_PUBLISH",
    "GCO_ENABLE_INFRASTRUCTURE_DEPLOY",
    "GCO_ENABLE_INFRASTRUCTURE_DESTROY",
    "GCO_ENABLE_DESTRUCTIVE_OPERATIONS",
    "GCO_ENABLE_MISSION",
    "GCO_ENABLE_LOCAL_METRICS",
    "GCO_ENABLE_LOCAL_STORAGE_SYNC",
    "GCO_ENABLE_SEMANTIC_PROGRESS",
    "GCO_ENABLE_CONFIG_MANAGEMENT",
    "GCO_ENABLE_SWARM",
    "GCO_ENABLE_RUNAI_CAPACITY",
    "GCO_ENABLE_SUPPORTABILITY",
    "GCO_ENABLE_QUOTA_REQUESTS",
)


def known_gco_mcp_flags() -> tuple[str, ...]:
    """Return every feature flag the GCO MCP server understands."""
    return _KNOWN_GCO_MCP_FLAGS


def resolve_mcp_flags(enable: tuple[str, ...]) -> dict[str, str]:
    """Translate ``--enable`` values into env vars for the gco MCP server.

    Accepts either the full env-var form (``GCO_ENABLE_MISSION``) or the
    bare suffix (``mission``, ``all-tools``, ``ALL_TOOLS``) and normalizes
    to the canonical name. Unknown flags raise ``ValueError`` listing the
    valid set — a typo should fail loudly at launch, not silently launch a
    session missing the tools the caller asked for.
    """
    known = known_gco_mcp_flags()
    by_name = {flag: flag for flag in known}
    by_suffix = {flag.removeprefix("GCO_ENABLE_"): flag for flag in known}

    resolved: dict[str, str] = {}
    for raw in enable:
        candidate = raw.strip().upper().replace("-", "_")
        flag = by_name.get(candidate) or by_suffix.get(candidate)
        if flag is None:
            suffixes = ", ".join(sorted(s.lower().replace("_", "-") for s in by_suffix))
            raise ValueError(
                f"Unknown GCO MCP feature flag {raw!r}. Valid flags: {suffixes} "
                "(or their full GCO_ENABLE_* names)."
            )
        resolved[flag] = "true"
    return resolved


def _gco_server_entry(mcp_env: dict[str, str] | None = None) -> dict[str, object]:
    """Build the ``gco`` MCP server entry for the session config.

    From a source checkout the server runs straight off the working tree
    (``python3 gco_mcp/run_mcp.py``) so local MCP changes are live. From an
    installed ``gco-cli`` it runs the release tag matching ``__version__``
    via ``uvx`` — the same no-clone form gco_mcp/README.md documents.

    ``mcp_env`` carries feature flags (``GCO_ENABLE_*``) and any other
    server environment (for example ``GCO_MCP_TOOL_SEARCH``) into the
    server process.
    """
    checkout = _source_checkout_root()
    entry: dict[str, object]
    if checkout is not None:
        entry = {
            "command": sys.executable or "python3",
            "args": [str(checkout / "gco_mcp" / "run_mcp.py")],
        }
    else:
        entry = {
            "command": "uvx",
            "args": [
                "--python",
                "3.14",
                "--from",
                "git+https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws.git"
                f"@v{__version__}",
                "gco-mcp",
            ],
        }
    if mcp_env:
        entry["env"] = dict(sorted(mcp_env.items()))
    return entry


def build_mcp_config(
    workspace: Path,
    include_companions: bool = True,
    gco_mcp_env: dict[str, str] | None = None,
) -> dict[str, dict[str, dict[str, object]]]:
    """Return the session ``mcpServers`` config for Claude Code.

    ``workspace`` replaces the ``{workspace}`` placeholder in companion
    args (the filesystem server's root), so file access is scoped to the
    directory autopilot was launched from. ``gco_mcp_env`` is applied to
    the gco server entry only — feature flags gate GCO tools, not the
    companions.
    """
    servers: dict[str, dict[str, object]] = {"gco": _gco_server_entry(gco_mcp_env)}
    if include_companions:
        for companion in COMPANION_MCP_SERVERS:
            if companion.url:
                servers[companion.name] = {"type": "http", "url": companion.url}
                continue
            entry: dict[str, object] = {
                "command": companion.command,
                "args": [
                    str(workspace) if arg == _WORKSPACE_PLACEHOLDER else arg
                    for arg in companion.args
                ],
            }
            if companion.env:
                entry["env"] = dict(companion.env)
            servers[companion.name] = entry
    return {"mcpServers": servers}


def config_path() -> Path:
    """Return the on-disk location of the generated session MCP config."""
    override = os.environ.get(_CONFIG_DIR_ENV)
    directory = Path(override).expanduser() if override else _DEFAULT_CONFIG_DIR
    return directory / _CONFIG_FILENAME


def write_mcp_config(config: dict[str, dict[str, dict[str, object]]]) -> Path:
    """Write the session MCP config and return its path."""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return path


def codex_home() -> Path:
    """Return GCO's isolated, persistent Codex home directory."""
    return config_path().parent / _CODEX_HOME_DIRNAME


def codex_config_path() -> Path:
    """Return the generated Codex config path under the isolated home."""
    return codex_home() / _CODEX_CONFIG_FILENAME


def _toml_string(value: str) -> str:
    """Encode one TOML basic string using JSON's compatible escaping."""
    return json.dumps(value, ensure_ascii=False)


def _toml_array(values: list[str]) -> str:
    return "[" + ", ".join(_toml_string(value) for value in values) + "]"


def build_codex_config_toml(
    mcp_config: dict[str, dict[str, dict[str, object]]],
    *,
    model: str,
    region: str,
    reasoning_effort: str | None,
) -> str:
    """Render a complete isolated Codex config with Bedrock and MCP servers.

    ``model_reasoning_effort`` is emitted only for the canonical GCO model.
    Explicit CLI/environment model overrides must use the selected model's own
    defaults instead of inheriting a potentially incompatible effort value.
    """
    lines = [
        f"model = {_toml_string(model)}",
        f"model_provider = {_toml_string(CODEX_BEDROCK_PROVIDER)}",
    ]
    if reasoning_effort is not None:
        lines.append(f"model_reasoning_effort = {_toml_string(reasoning_effort)}")
    lines.extend(
        [
            "check_for_update_on_startup = false",
            "",
            f"[model_providers.{CODEX_BEDROCK_PROVIDER}]",
            'wire_api = "responses"',
            "",
            f"[model_providers.{CODEX_BEDROCK_PROVIDER}.aws]",
            f"region = {_toml_string(region)}",
        ]
    )
    servers = mcp_config["mcpServers"]
    for name in sorted(servers):
        entry = servers[name]
        url = entry.get("url")
        if url is not None:
            if not isinstance(url, str) or not url:
                raise ValueError(f"Codex MCP server {name!r} url must be a non-empty string")
            lines.extend(
                [
                    "",
                    f"[mcp_servers.{_toml_string(name)}]",
                    f"url = {_toml_string(url)}",
                    "enabled = true",
                    f"startup_timeout_sec = {CODEX_MCP_STARTUP_TIMEOUT_SECONDS}",
                ]
            )
            continue
        command = entry.get("command")
        args = entry.get("args", [])
        if not isinstance(command, str) or not command:
            raise ValueError(f"Codex MCP server {name!r} has no command")
        if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
            raise ValueError(f"Codex MCP server {name!r} args must be strings")
        table_name = _toml_string(name)
        lines.extend(
            [
                "",
                f"[mcp_servers.{table_name}]",
                f"command = {_toml_string(command)}",
                f"args = {_toml_array(args)}",
                "enabled = true",
                f"startup_timeout_sec = {CODEX_MCP_STARTUP_TIMEOUT_SECONDS}",
            ]
        )
        environment = entry.get("env")
        if environment:
            if not isinstance(environment, dict) or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in environment.items()
            ):
                raise ValueError(f"Codex MCP server {name!r} env must contain strings")
            lines.extend(["", f"[mcp_servers.{table_name}.env]"])
            for key, value in sorted(environment.items()):
                lines.append(f"{_toml_string(key)} = {_toml_string(value)}")
    return "\n".join(lines) + "\n"


def write_codex_config(content: str) -> Path:
    """Write the generated Codex configuration inside isolated CODEX_HOME."""
    path = codex_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def opencode_home() -> Path:
    """Return GCO's persistent OpenCode directory under the autopilot config dir."""
    return config_path().parent / _OPENCODE_HOME_DIRNAME


def opencode_config_path() -> Path:
    """Return the generated ``opencode.json`` path GCO hands to ``OPENCODE_CONFIG``."""
    return opencode_home() / _OPENCODE_CONFIG_FILENAME


def opencode_model_selector(model: str) -> str:
    """Return OpenCode's ``provider/model`` selector for a Bedrock model id."""
    return f"{OPENCODE_BEDROCK_PROVIDER}/{model}"


def opencode_aws_profile() -> str | None:
    """Return the AWS named profile the generated OpenCode config pins, if any.

    When the environment already carries a credential source OpenCode
    recognises (see :data:`_OPENCODE_AWS_CREDENTIAL_SOURCE_ENV`), nothing is
    pinned and the SDK's standard default chain runs untouched — static keys,
    ``AWS_PROFILE``, web-identity and container credentials all keep working
    exactly as they do for the AWS CLI. Only a completely empty environment
    names ``default`` (see :data:`_OPENCODE_DEFAULT_AWS_PROFILE`) so the
    provider loads for ``~/.aws`` and instance-role users.
    """
    if any(os.environ.get(name, "").strip() for name in _OPENCODE_AWS_CREDENTIAL_SOURCE_ENV):
        return None
    return _OPENCODE_DEFAULT_AWS_PROFILE


def opencode_model_declaration(model: str) -> dict[str, object]:
    """Return the ``provider.amazon-bedrock.models`` entry for one model id.

    Every selected model is declared so a brand-new inference profile that
    OpenCode's models.dev catalog has not picked up yet still launches instead
    of failing with ``ModelNotFoundError``. OpenCode merges a declaration over
    its catalog entry field by field, so a catalogued model keeps the
    catalog's card. Lines listed in :data:`_OPENCODE_BEDROCK_MODEL_METADATA`
    carry their full metadata, with the geography folded into the display name
    the way models.dev does.

    Every declaration sets ``status`` to ``active``. OpenCode removes a model
    whose catalog status is ``deprecated`` unless the config says otherwise
    (``provider.ts`` in OpenCode 1.19.6), and models.dev marks a line
    deprecated while Bedrock still serves it: on 2026-12-22 it deprecated
    Kimi K3, the shipped default, which Bedrock reported ``ACTIVE``, and every
    session failed with ``ProviderModelNotFoundError``. The model was chosen
    explicitly, and Bedrock's own answer is the one that matters, so a model
    Bedrock has retired fails there with Bedrock's error.
    """
    base = INFERENCE_PROFILE_GEO_PREFIX_RE.sub("", model)
    metadata = _OPENCODE_BEDROCK_MODEL_METADATA.get(base)
    if metadata is None:
        return {"status": "active"}
    declaration: dict[str, object] = json.loads(json.dumps(metadata))
    declaration["status"] = "active"
    geography = model[: len(model) - len(base)].rstrip(".")
    if geography:
        label = geography.capitalize() if geography == "global" else geography.upper()
        declaration["name"] = f"{metadata['name']} ({label})"
    return declaration


def build_opencode_config(
    mcp_config: dict[str, dict[str, dict[str, object]]],
    *,
    model: str,
    region: str,
    small_model: str | None = None,
    skills_paths: tuple[Path, ...] = (),
) -> dict[str, object]:
    """Render the complete ``opencode.json`` for an Autopilot session.

    OpenCode merges this file above the user's global config (and GCO
    disables project-level config for the session), so every key here is
    authoritative: the Bedrock provider and model, the update and sharing
    policy, the MCP server set, and the ``ask`` permission floor for edits and
    shell commands (OpenCode's native default is allow-all; pass ``-- --auto``
    to opt back in for one session). MCP entries follow OpenCode's ``local``
    shape: ``command`` is a single argv list and the timeout is in
    milliseconds.

    ``small_model`` is always pinned. Left unset, OpenCode picks a "cheaper"
    catalog model for title generation on its own — on Bedrock that is a
    Claude Haiku profile, so every Kimi session would silently invoke an
    Anthropic model the caller never chose (and that needs the one-time
    Anthropic first-time-use form). The session model is the default; the
    fast-model option overrides it.
    """
    resolved_small_model = small_model or model
    models: dict[str, object] = {model: opencode_model_declaration(model)}
    models.setdefault(resolved_small_model, opencode_model_declaration(resolved_small_model))
    options: dict[str, object] = {"region": region}
    profile = opencode_aws_profile()
    if profile is not None:
        options["profile"] = profile
    provider: dict[str, object] = {"options": options, "models": models}
    config: dict[str, object] = {
        "$schema": _OPENCODE_CONFIG_SCHEMA,
        "model": opencode_model_selector(model),
        "small_model": opencode_model_selector(resolved_small_model),
        "autoupdate": False,
        "share": "disabled",
        "permission": {"edit": "ask", "bash": "ask"},
        "provider": {OPENCODE_BEDROCK_PROVIDER: provider},
    }
    servers = mcp_config["mcpServers"]
    rendered: dict[str, object] = {}
    for name in sorted(servers):
        entry = servers[name]
        url = entry.get("url")
        if url is not None:
            if not isinstance(url, str) or not url:
                raise ValueError(f"OpenCode MCP server {name!r} url must be a non-empty string")
            rendered[name] = {
                "type": "remote",
                "url": url,
                "enabled": True,
                "timeout": OPENCODE_MCP_TIMEOUT_MS,
            }
            continue
        command = entry.get("command")
        args = entry.get("args", [])
        if not isinstance(command, str) or not command:
            raise ValueError(f"OpenCode MCP server {name!r} has no command")
        if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
            raise ValueError(f"OpenCode MCP server {name!r} args must be strings")
        server: dict[str, object] = {
            "type": "local",
            "command": [command, *args],
            "enabled": True,
            "timeout": OPENCODE_MCP_TIMEOUT_MS,
        }
        environment = entry.get("env")
        if environment:
            if not isinstance(environment, dict) or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in environment.items()
            ):
                raise ValueError(f"OpenCode MCP server {name!r} env must contain strings")
            server["environment"] = dict(sorted(environment.items()))
        rendered[name] = server
    config["mcp"] = rendered
    if skills_paths:
        config["skills"] = {"paths": [str(path) for path in skills_paths]}
    return config


def write_opencode_config(config: dict[str, object]) -> Path:
    """Write the generated ``opencode.json`` and return its path."""
    path = opencode_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return path


def resolve_opencode_skills_paths(skills_dirs: tuple[str, ...]) -> tuple[Path, ...]:
    """Validate ``--skills`` sources and return the absolute paths OpenCode scans.

    OpenCode discovers ``**/SKILL.md`` under each ``skills.paths`` entry, so
    the validated source directories are referenced in place — nothing is
    copied, and edits to a skill are live on the next launch.
    """
    validate_imports(skills_dirs, ())
    resolved: list[Path] = []
    seen: set[Path] = set()
    for item in skills_dirs:
        path = Path(item).expanduser().resolve()
        if path not in seen:
            seen.add(path)
            resolved.append(path)
    return tuple(resolved)


def _selected_model_override(
    explicit: str | None,
    env_names: tuple[str, ...],
) -> tuple[str | None, str | None]:
    """Return the highest-precedence model override and its user-facing source.

    Presence, not truthiness, selects a source so a blank high-precedence value
    fails closed instead of silently falling through to another model.
    """
    if explicit is not None:
        raw_value = explicit
        source = "--model"
    else:
        for env_name in env_names:
            if env_name in os.environ:
                raw_value = os.environ[env_name]
                source = env_name
                break
        else:
            return None, None
    value = raw_value.strip()
    if not value:
        raise ValueError(f"{source} must be a non-empty Bedrock model id")
    return value, source


def resolve_model(explicit: str | None) -> tuple[str, list[str]]:
    """Resolve the Claude Bedrock model with strict override validation.

    Precedence: ``--model`` flag > ``GCO_AUTOPILOT_MODEL`` env > the
    ``cdk.json`` Claude Code default
    (``context.bedrock.claude_code_default_model_id``, deliberately separate
    from the advisory default Mission and the capacity advisor share). The
    result is advisory-validated only: Bedrock ids for Claude contain
    ``anthropic``/``claude``, but application inference-profile ARNs are
    opaque, so an unfamiliar id produces a warning rather than a refusal.
    """
    warnings: list[str] = []
    override, _source = _selected_model_override(explicit, (_MODEL_ENV,))
    model = override if override is not None else get_default_claude_code_model_id()
    lowered = model.lower()
    if "anthropic" not in lowered and "claude" not in lowered:
        warnings.append(
            f"Model id {model!r} does not look like a Claude model on Bedrock. "
            "Claude Code is tuned for Claude models; continuing anyway."
        )
    return model, warnings


def resolve_codex_model(explicit: str | None) -> tuple[str, list[str]]:
    """Resolve Codex model: flag > Codex env > generic env > cdk.json."""
    warnings: list[str] = []
    override, _source = _selected_model_override(
        explicit,
        (_CODEX_MODEL_ENV, _MODEL_ENV),
    )
    model = override if override is not None else get_default_codex_model_id()
    lowered = model.lower()
    if "openai" not in lowered and "gpt" not in lowered:
        warnings.append(
            f"Model id {model!r} does not look like an OpenAI model on Bedrock; "
            "continuing with the explicit override."
        )
    return model, warnings


def resolve_codex_reasoning_effort(explicit_model: str | None = None) -> str | None:
    """Return canonical Codex effort only when no model override was selected."""
    override, _source = _selected_model_override(
        explicit_model,
        (_CODEX_MODEL_ENV, _MODEL_ENV),
    )
    if override is not None:
        return None
    return get_default_codex_reasoning_effort()


def resolve_opencode_model(explicit: str | None) -> tuple[str, list[str]]:
    """Resolve OpenCode model: flag > OpenCode env > generic env > cdk.json.

    OpenCode is vendor-neutral, so unlike the Claude and Codex resolvers no
    model family is preferred. The advisory check catches the one likely
    mistake instead: pasting a vendor or models.dev name (``kimi-k3``) rather
    than the Bedrock id. Bedrock ids and inference profiles are dotted
    (``provider.model`` or ``geo.provider.model``) and application inference
    profiles are ARNs; anything else is almost certainly not addressable.
    """
    warnings: list[str] = []
    override, _source = _selected_model_override(
        explicit,
        (_OPENCODE_MODEL_ENV, _MODEL_ENV),
    )
    model = override if override is not None else get_default_opencode_model_id()
    if "." not in model and not model.startswith("arn:"):
        warnings.append(
            f"Model id {model!r} does not look like a Bedrock model id or inference "
            "profile (expected provider.model, geo.provider.model, or an ARN); "
            "continuing anyway."
        )
    return model, warnings


def resolve_small_fast_model(explicit: str | None) -> str | None:
    """Resolve Claude's optional fast model, rejecting configured blank values."""
    if explicit is not None:
        raw_value = explicit
        source = "--small-fast-model"
    elif _SMALL_FAST_MODEL_ENV in os.environ:
        raw_value = os.environ[_SMALL_FAST_MODEL_ENV]
        source = _SMALL_FAST_MODEL_ENV
    else:
        return None
    value = raw_value.strip()
    if not value:
        raise ValueError(f"{source} must be a non-empty Bedrock model id")
    return value


def build_claude_env(
    model: str,
    region: str,
    small_fast_model: str | None = None,
) -> dict[str, str]:
    """Return the environment for the Claude Code process.

    Starts from the caller's environment so AWS credentials, profiles, and
    proxies pass through untouched. An ``AWS_REGION`` already set by the
    caller wins over the GCO-configured region — least surprise for anyone
    juggling AWS environments — and ``ANTHROPIC_SMALL_FAST_MODEL`` is only
    set when a background model was explicitly chosen.
    """
    env = dict(os.environ)
    env["CLAUDE_CODE_USE_BEDROCK"] = "1"
    env["DISABLE_AUTOUPDATER"] = "1"
    env["ANTHROPIC_MODEL"] = model
    env.setdefault("AWS_REGION", region)
    if small_fast_model:
        env["ANTHROPIC_SMALL_FAST_MODEL"] = small_fast_model
    return env


def build_codex_env(region: str) -> dict[str, str]:
    """Return an isolated Codex environment while preserving AWS credentials."""
    env = dict(os.environ)
    env.setdefault("AWS_REGION", region)
    env["CODEX_HOME"] = str(codex_home())
    return env


def build_opencode_env(region: str) -> dict[str, str]:
    """Return the OpenCode environment while preserving AWS credentials.

    ``OPENCODE_CONFIG`` points at the generated ``opencode.json``, which
    OpenCode merges above the user's global ``~/.config/opencode`` config so
    GCO's keys win on every conflict. ``OPENCODE_DISABLE_PROJECT_CONFIG`` is
    the OpenCode equivalent of Codex's untrusted-project policy: no
    ``opencode.json`` or ``.opencode/`` directory in the launch tree can layer
    over the plan. Autoupdate is disabled at the environment level too so the
    pinned binary stays pinned even when the config key is overridden.
    """
    env = dict(os.environ)
    env.setdefault("AWS_REGION", region)
    env["OPENCODE_CONFIG"] = str(opencode_config_path())
    env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
    env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    return env


def effective_aws_region(default_region: str) -> str:
    """Resolve the AWS SDK region Codex and its generated config should share."""
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or default_region


def find_claude_binary() -> str | None:
    """Return the resolved ``claude`` executable path, or ``None``."""
    return shutil.which("claude")


def find_codex_binary() -> str | None:
    """Return the resolved ``codex`` executable path, or ``None``."""
    return shutil.which("codex")


def find_opencode_binary() -> str | None:
    """Return the resolved ``opencode`` executable path, or ``None``."""
    return shutil.which("opencode")


def plugin_paths_requested(cli_plugins: tuple[str, ...]) -> bool:
    """Return whether CLI or environment requested a Claude Code plugin."""
    if cli_plugins:
        return True
    return any(part.strip() for part in os.environ.get(_PLUGIN_DIRS_ENV, "").split(":"))


def resolve_plugin_paths(cli_plugins: tuple[str, ...]) -> list[Path]:
    """Resolve the plugin dirs/zips this session loads, validating each.

    Merges ``--plugin`` flags with the ``GCO_AUTOPILOT_PLUGIN_DIRS``
    environment variable (colon-separated, for the "always bring my team's
    plugin" case). A missing path raises ``ValueError`` — silently launching
    without the skills someone asked for is the failure mode this guards.
    """
    raw: list[str] = list(cli_plugins)
    env_value = os.environ.get(_PLUGIN_DIRS_ENV, "")
    raw.extend(part for part in env_value.split(":") if part.strip())

    resolved: list[Path] = []
    seen: set[Path] = set()
    for item in raw:
        path = Path(item).expanduser()
        if not path.exists():
            raise ValueError(f"Plugin path does not exist: {path}")
        path = path.resolve()
        if path not in seen:
            seen.add(path)
            resolved.append(path)
    return resolved


def validate_imports(
    skills_dirs: tuple[str, ...],
    agents_dirs: tuple[str, ...],
) -> None:
    """Validate ``--skills`` / ``--agents`` sources without staging anything.

    Shared by the dry-run/plan path (which must not write) and by
    :func:`stage_imports`. ``skills_dirs`` entries must contain at least one
    ``*/SKILL.md``; ``agents_dirs`` entries at least one ``*.md``. Anything
    else raises ``ValueError`` — an empty import is a typo'd path, not a
    preference.
    """
    for kind, sources, marker in (
        ("skills", skills_dirs, "*/SKILL.md"),
        ("agents", agents_dirs, "*.md"),
    ):
        for source_raw in sources:
            source = Path(source_raw).expanduser()
            if not source.is_dir():
                raise ValueError(f"--{kind} path is not a directory: {source}")
            if not any(source.glob(marker)):
                raise ValueError(
                    f"--{kind} directory {source} contains no {marker} — "
                    "check the path (skills are one subdirectory per skill "
                    "with a SKILL.md; agents are *.md files)."
                )


def stage_imports(
    skills_dirs: tuple[str, ...],
    agents_dirs: tuple[str, ...],
) -> Path | None:
    """Package loose skills/agents directories as a session plugin.

    Claude Code loads skills and agents from ``~/.claude`` and the
    workspace's ``.claude`` automatically; this exists for everything
    *else* — a team repo of skills, a scratch directory of agent files —
    without copying anything into the user's project or personal config.
    The staged plugin lives next to the generated MCP config, is rebuilt
    from scratch on every launch (hand edits do not survive), and is
    handed to claude with ``--plugin-dir``.

    Sources are validated by :func:`validate_imports` first. Returns the
    plugin directory, or ``None`` when nothing was imported.
    """
    if not skills_dirs and not agents_dirs:
        return None
    validate_imports(skills_dirs, agents_dirs)

    plugin_root = config_path().parent / _IMPORTS_PLUGIN_NAME
    shutil.rmtree(plugin_root, ignore_errors=True)
    manifest_dir = plugin_root / ".claude-plugin"
    manifest_dir.mkdir(parents=True)
    manifest = {
        "name": _IMPORTS_PLUGIN_NAME,
        "version": __version__,
        "description": (
            "Session-scoped skills/agents imported by `gco autopilot "
            "--skills/--agents`. Regenerated on every launch."
        ),
    }
    (manifest_dir / "plugin.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )

    for kind, sources in (("skills", skills_dirs), ("agents", agents_dirs)):
        destination = plugin_root / kind
        for source_raw in sources:
            source = Path(source_raw).expanduser()
            shutil.copytree(source, destination, dirs_exist_ok=True)
    return plugin_root


def stage_codex_skills(skills_dirs: tuple[str, ...]) -> Path | None:
    """Rebuild GCO's isolated Codex skills directory from validated sources."""
    destination = codex_home() / _CODEX_SKILLS_DIRNAME
    shutil.rmtree(destination, ignore_errors=True)
    if not skills_dirs:
        return None
    validate_imports(skills_dirs, ())
    destination.mkdir(parents=True)
    for source_raw in skills_dirs:
        shutil.copytree(
            Path(source_raw).expanduser(),
            destination,
            dirs_exist_ok=True,
        )
    return destination


def build_plugin_args(plugin_paths: list[Path]) -> tuple[str, ...]:
    """Render plugin paths as claude's repeatable ``--plugin-dir`` flags."""
    args: list[str] = []
    for path in plugin_paths:
        args.extend(("--plugin-dir", str(path)))
    return tuple(args)


#: Where Claude Code keeps per-project conversation transcripts.
_CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"


def _claude_project_dir_name(workspace: Path) -> str:
    """Return Claude Code's directory name for a workspace path.

    Claude Code names each entry under ``~/.claude/projects`` by replacing
    every non-alphanumeric character of the absolute workspace path with
    ``-`` (so ``/Users/dev/my_repo`` becomes ``-Users-dev-my-repo``).
    """
    return re.sub(r"[^A-Za-z0-9]", "-", str(workspace))


def has_resumable_session(workspace: Path) -> bool:
    """Return whether Claude Code has a previous session for ``workspace``.

    Peeks at Claude Code's own transcript store (one ``*.jsonl`` per
    conversation). The layout is Claude Code internal, so this check is
    deliberately fail-quiet: if the directory scheme ever changes, the
    resume prompt silently stops appearing while the explicit
    ``--continue`` / ``--resume`` flags — which claude interprets itself —
    keep working unchanged.
    """
    try:
        project_dir = _CLAUDE_PROJECTS_DIR / _claude_project_dir_name(workspace)
        return any(project_dir.glob("*.jsonl"))
    except OSError:
        return False


def claude_install_command() -> list[str]:
    """Return the pinned, reproducible Claude Code install command.

    ``--allow-scripts`` names exactly this one package: Claude Code's
    postinstall downloads the platform-native binary, and npm >= 12 blocks
    lifecycle scripts by default, which would otherwise leave a shim on
    PATH that fails with ``Exec format error`` on launch. Older npm (< 12)
    accepts and ignores the flag, so one command form works everywhere.
    """
    return [
        "npm",
        "install",
        "-g",
        f"--allow-scripts={CLAUDE_CODE_PACKAGE}",
        f"{CLAUDE_CODE_PACKAGE}@{CLAUDE_CODE_VERSION}",
    ]


def install_claude_code() -> int:
    """Install the pinned Claude Code release; return the npm exit code."""
    if shutil.which("npm") is None:
        return 127
    return subprocess.call(claude_install_command())


def codex_install_command() -> list[str]:
    """Return the exact pinned Codex npm install command."""
    return ["npm", "install", "-g", f"{CODEX_PACKAGE}@{CODEX_VERSION}"]


def install_codex() -> int:
    """Install the pinned Codex release; return the npm exit code."""
    if shutil.which("npm") is None:
        return 127
    return subprocess.call(codex_install_command())


def opencode_install_command() -> list[str]:
    """Return the pinned, reproducible OpenCode install command.

    Like Claude Code, ``opencode-ai`` ships a shim whose postinstall fetches
    the platform-native binary; when npm >= 12 blocks lifecycle scripts the
    shim on PATH only prints "postinstall script was not run" and exits 1.
    ``--allow-scripts`` names exactly this one package and is ignored by older
    npm, so one command form works everywhere.
    """
    return [
        "npm",
        "install",
        "-g",
        f"--allow-scripts={OPENCODE_PACKAGE}",
        f"{OPENCODE_PACKAGE}@{OPENCODE_VERSION}",
    ]


def install_opencode() -> int:
    """Install the pinned OpenCode release; return the npm exit code."""
    if shutil.which("npm") is None:
        return 127
    return subprocess.call(opencode_install_command())


def build_launch_argv(
    claude_binary: str,
    mcp_config: Path,
    extra_args: tuple[str, ...] = (),
    resume_args: tuple[str, ...] = (),
    plugin_args: tuple[str, ...] = (),
) -> list[str]:
    """Return the Claude Code argv for a hermetic autopilot session.

    ``--strict-mcp-config`` makes the generated config the *only* MCP
    config: personal ``~/.claude`` servers and project ``.mcp.json`` files
    are ignored, so every autopilot session starts from the same known-good
    server set. ``resume_args`` carries claude's native session-resumption
    flags (``--continue`` / ``--resume [id]``) when the caller asked to
    pick up an earlier conversation; the resumed session still runs under
    this launch's MCP config and Bedrock environment. ``plugin_args``
    carries the ``--plugin-dir`` flags for session-scoped plugins and the
    staged skills/agents imports.
    """
    return [
        claude_binary,
        "--mcp-config",
        str(mcp_config),
        "--strict-mcp-config",
        *plugin_args,
        *resume_args,
        *extra_args,
    ]


def codex_project_root(workspace: Path) -> Path:
    """Return Codex's normalized project root for a run-scoped trust policy.

    Codex 0.150.1 loads a trusted project's ``.codex/config.toml`` above its
    user config, even when ``CODEX_HOME`` is isolated. Its Git project identity
    follows the common Git directory, so linked worktrees resolve to the main
    checkout. Outside Git, the launch directory itself is the project root.
    """
    resolved = workspace.resolve()
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=resolved,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except OSError, subprocess.TimeoutExpired:
        return resolved
    if result.returncode != 0 or not result.stdout.strip():
        return resolved
    return Path(result.stdout.strip()).resolve().parent


def build_codex_owned_args(
    *,
    model: str,
    region: str,
    reasoning_effort: str | None,
    workspace: Path,
) -> tuple[str, ...]:
    """Return session-precedence controls that keep the Codex plan authoritative.

    ``CODEX_HOME`` isolates personal user state, but Codex 0.150.1 otherwise
    layers trusted project configuration above the generated TOML. Marking the
    discovered project root untrusted for this launch disables that project
    layer without persisting trust state. Scalar Bedrock/update controls are
    repeated at session precedence as defense in depth. Organization-managed
    policy remains authoritative by Codex design.
    """
    project_root = codex_project_root(workspace)
    assignments = [
        f"model_provider={_toml_string(CODEX_BEDROCK_PROVIDER)}",
        (f"model_providers.{CODEX_BEDROCK_PROVIDER}.wire_api={_toml_string('responses')}"),
        (f"model_providers.{CODEX_BEDROCK_PROVIDER}.aws.region={_toml_string(region)}"),
        "check_for_update_on_startup=false",
        (f'projects={{{_toml_string(str(project_root))}={{trust_level="untrusted"}}}}'),
    ]
    if reasoning_effort is not None:
        assignments.insert(
            1,
            f"model_reasoning_effort={_toml_string(reasoning_effort)}",
        )

    args = ["--model", model]
    for assignment in assignments:
        args.extend(("-c", assignment))
    return tuple(args)


def build_codex_launch_argv(
    codex_binary: str,
    *,
    root_args: tuple[str, ...] = (),
    resume_args: tuple[str, ...] = (),
    extra_args: tuple[str, ...] = (),
) -> list[str]:
    """Return Codex argv in native root → resume-selector → passthrough order."""
    return [codex_binary, *root_args, *resume_args, *extra_args]


def exec_claude(argv: list[str], env: dict[str, str]) -> int:
    """Hand the terminal over to Claude Code.

    On POSIX the process image is replaced (``execvpe``) so the terminal
    *becomes* the session — no wrapper process lingers, signals and TTY
    behavior are exactly claude's own. ``execvpe`` does not return on
    success. Windows has no true exec, so the session runs as a child
    process and its exit code is propagated.
    """
    if sys.platform == "win32":
        return subprocess.call(argv, env=env)
    # Replacing the process is the point: the terminal becomes the agent
    # session. argv is the launcher built by this module, never a shell string.
    os.execvpe(argv[0], argv, env)  # nosec B606
    raise AssertionError("unreachable: execvpe replaces the process on success")


def exec_codex(argv: list[str], env: dict[str, str]) -> int:
    """Hand the terminal over to Codex using the same process semantics."""
    return exec_claude(argv, env)


def build_opencode_owned_args(*, model: str) -> tuple[str, ...]:
    """Return the session-precedence controls that keep the OpenCode plan authoritative.

    The generated config already names the model, but OpenCode's CLI flags
    outrank every config file, so the selector is repeated on argv as defense
    in depth against ``OPENCODE_CONFIG_CONTENT`` or a stray global default.
    """
    return ("--model", opencode_model_selector(model))


#: OpenCode subcommands that are utilities rather than sessions (``mcp list``,
#: ``models``, ``providers``, ...). Each parses a strict option set of its
#: own, so the session flags (``--model``, ``--continue``/``--session``) are
#: withheld for them: passing ``--model`` to ``mcp list`` makes OpenCode print
#: usage and exit instead of running the command. The generated config still
#: carries the model, so nothing about the plan is lost. The root TUI (a
#: flag, a project path, or nothing) and ``run`` remain sessions.
_OPENCODE_UTILITY_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "acp",
        "agent",
        "attach",
        "auth",
        "completion",
        "db",
        "debug",
        "export",
        "github",
        "import",
        "mcp",
        "models",
        "plug",
        "plugin",
        "providers",
        "serve",
        "session",
        "stats",
        "uninstall",
        "web",
    }
)


def opencode_utility_invocation(extra_args: tuple[str, ...]) -> bool:
    """Return True when the passthrough targets a non-session OpenCode subcommand."""
    return bool(extra_args) and extra_args[0] in _OPENCODE_UTILITY_SUBCOMMANDS


def build_opencode_launch_argv(
    opencode_binary: str,
    *,
    root_args: tuple[str, ...] = (),
    resume_args: tuple[str, ...] = (),
    extra_args: tuple[str, ...] = (),
) -> list[str]:
    """Return OpenCode argv in owned-flags → resume-selector → passthrough order.

    Utility subcommands (see :data:`_OPENCODE_UTILITY_SUBCOMMANDS`) receive the
    passthrough verbatim: they reject the session flags, and they read the
    model and MCP set from the generated config anyway.
    """
    if opencode_utility_invocation(extra_args):
        return [opencode_binary, *extra_args]
    return [opencode_binary, *root_args, *resume_args, *extra_args]


def exec_opencode(argv: list[str], env: dict[str, str]) -> int:
    """Hand the terminal over to OpenCode using the same process semantics."""
    return exec_claude(argv, env)
