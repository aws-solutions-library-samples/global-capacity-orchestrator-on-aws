"""Single source for the Autopilot facts and assertions CI jobs share.

Unit, CLI container, and boot jobs use this module instead of duplicating
expected models, pins, generated-config shapes, or companion-server lists.
Every fact is derived from production modules, so no release literal lives
here to update separately.

Print subcommands accept ``--engine`` (default: ``claude-code``):

    pin                         selected engine's pinned CLI version
    install-command             exact lazy npm install command
    default-model               shipped Bedrock default model id
    expected-servers            expected MCP server names, one per line

Verification subcommands:

    verify-config PATH          validate Claude's --print-config JSON
    verify-codex-config PATH    validate Codex's --print-config TOML
        [--region REGION]         require the Bedrock provider region
    verify-opencode-config PATH validate OpenCode's --print-config JSON
        [--region REGION]         require the Bedrock provider region
        [--small-model MODEL]     expected small_model (default: session model)
        [--profile NAME]          require this pinned AWS profile
        [--no-profile]            require no pinned AWS profile (env creds)
        [--no-companions]         expect only the gco server
        [--expect-gco-env K=V]    require a gco-only env pair (repeatable)
        [--gco-args ARG]          require exact gco args (repeatable, ordered)
    verify-plan PATH            validate a -o json --dry-run plan
        [--engine ENGINE]
        [--claude-binary present|absent]
        [--codex-binary present|absent]
        [--opencode-binary present|absent]

Importable for pytest: ``expected_servers()``, ``verify_config()``,
``verify_codex_config()``, ``verify_opencode_config()``, ``verify_plan()``,
``main()``.
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from cli.autopilot import (  # noqa: E402
    CLAUDE_CODE_PACKAGE,
    CLAUDE_CODE_VERSION,
    CODEX_BEDROCK_PROVIDER,
    CODEX_MCP_STARTUP_TIMEOUT_SECONDS,
    CODEX_PACKAGE,
    CODEX_VERSION,
    COMPANION_MCP_SERVERS,
    OPENCODE_BEDROCK_PROVIDER,
    OPENCODE_MCP_TIMEOUT_MS,
    OPENCODE_PACKAGE,
    OPENCODE_VERSION,
    AutopilotEngine,
    claude_install_command,
    codex_install_command,
    opencode_install_command,
)
from gco.bedrock import (  # noqa: E402
    get_default_claude_code_model_id,
    get_default_codex_model_id,
    get_default_codex_reasoning_effort,
    get_default_opencode_model_id,
)

#: Companions deliberately pruned from the curated registry; their names
#: must never reappear anywhere in a generated session config.
PRUNED_PACKAGES: tuple[str, ...] = ("mcp-server-fetch", "mcp-server-calculator", "mcp-deepwiki")
_ENGINE_CHOICES = tuple(engine.value for engine in AutopilotEngine)

#: Dry-run plan fields that must be populated for the selected engine and
#: ``None`` for every other engine (``(pin_field, binary_field)``).
_PLAN_ENGINE_FIELDS: dict[AutopilotEngine, tuple[str, str]] = {
    AutopilotEngine.CLAUDE_CODE: ("claude_code_pin", "claude_binary"),
    AutopilotEngine.CODEX: ("codex_pin", "codex_binary"),
    AutopilotEngine.OPENCODE: ("opencode_pin", "opencode_binary"),
}

#: Generated-config plan fields, keyed by the only engine allowed to fill them.
_PLAN_GENERATED_CONFIG_FIELDS: dict[str, AutopilotEngine] = {
    "codex_config": AutopilotEngine.CODEX,
    "opencode_config": AutopilotEngine.OPENCODE,
}

#: Permission floor the generated OpenCode config must carry.
OPENCODE_PERMISSION_FLOOR: dict[str, str] = {"edit": "ask", "bash": "ask"}


def remote_companions() -> dict[str, str]:
    """Return each remote companion's name and its Streamable HTTP URL."""
    return {companion.name: companion.url for companion in COMPANION_MCP_SERVERS if companion.url}


def expected_servers(include_companions: bool = True) -> list[str]:
    """Return the exact MCP server set a generated session config must carry."""
    names = {"gco"}
    if include_companions:
        names |= {companion.name for companion in COMPANION_MCP_SERVERS}
    return sorted(names)


def _verify_server_mapping(
    servers: Any,
    *,
    include_companions: bool,
    expect_gco_env: dict[str, str] | None,
    gco_args: list[str] | None,
) -> list[str]:
    if not isinstance(servers, dict):
        return ["config carries no MCP server mapping"]

    problems: list[str] = []
    expected = expected_servers(include_companions)
    actual = sorted(servers)
    if actual != expected:
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        problems.append(f"server set mismatch: missing={missing} unexpected={extra}")

    remote = remote_companions()
    for name, entry in sorted(servers.items()):
        if not isinstance(entry, dict):
            problems.append(f"{name}: entry must be a mapping, got {entry!r}")
            continue
        if name in remote:
            if entry.get("url") != remote[name]:
                problems.append(f"{name}: url must be {remote[name]!r}, got {entry.get('url')!r}")
            if "command" in entry:
                problems.append(f"{name}: a remote companion must not carry a launch command")
            continue
        command = entry.get("command")
        if not isinstance(command, str) or not command:
            problems.append(f"{name}: command must be a non-empty string, got {command!r}")
        args = entry.get("args")
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            problems.append(f"{name}: args must be a list of strings, got {args!r}")

    text = json.dumps(servers)
    for pruned in PRUNED_PACKAGES:
        if pruned in text:
            problems.append(f"pruned package {pruned!r} reappeared in the generated config")

    gco_entry = servers.get("gco", {})
    if not isinstance(gco_entry, dict):
        gco_entry = {}
    if expect_gco_env is not None:
        gco_env = gco_entry.get("env", {})
        if not isinstance(gco_env, dict):
            gco_env = {}
        for key, value in sorted(expect_gco_env.items()):
            if gco_env.get(key) != value:
                problems.append(f"gco env {key!r}: expected {value!r}, got {gco_env.get(key)!r}")
        for name, entry in sorted(servers.items()):
            if name == "gco" or not isinstance(entry, dict):
                continue
            environment = entry.get("env", {})
            leaked = set(expect_gco_env) & set(environment if isinstance(environment, dict) else {})
            if leaked:
                problems.append(f"gco-only env leaked onto {name}: {sorted(leaked)}")
    if gco_args is not None and gco_entry.get("args") != gco_args:
        problems.append(f"gco args: expected {gco_args!r}, got {gco_entry.get('args')!r}")

    return problems


def verify_config(
    config: dict[str, Any],
    include_companions: bool = True,
    expect_gco_env: dict[str, str] | None = None,
    gco_args: list[str] | None = None,
) -> list[str]:
    """Return every problem with Claude's generated MCP JSON (empty = valid)."""
    servers = config.get("mcpServers")
    if not isinstance(servers, dict):
        return ["config carries no mcpServers mapping"]
    return _verify_server_mapping(
        servers,
        include_companions=include_companions,
        expect_gco_env=expect_gco_env,
        gco_args=gco_args,
    )


def verify_codex_config(
    config: dict[str, Any],
    include_companions: bool = True,
    expect_gco_env: dict[str, str] | None = None,
    gco_args: list[str] | None = None,
    expected_region: str | None = None,
) -> list[str]:
    """Return every problem with Codex's generated TOML config (empty = valid)."""
    problems: list[str] = []
    expected_model = get_default_codex_model_id()
    if config.get("model") != expected_model:
        problems.append(
            f"Codex model {config.get('model')!r} != shipped default {expected_model!r}"
        )
    if config.get("model_provider") != CODEX_BEDROCK_PROVIDER:
        problems.append(
            f"Codex provider {config.get('model_provider')!r} != {CODEX_BEDROCK_PROVIDER!r}"
        )
    expected_reasoning = get_default_codex_reasoning_effort()
    if config.get("model_reasoning_effort") != expected_reasoning:
        problems.append(
            "Codex reasoning effort "
            f"{config.get('model_reasoning_effort')!r} != {expected_reasoning!r}"
        )
    if config.get("check_for_update_on_startup") is not False:
        problems.append("Codex update checks must be disabled in the generated config")

    providers = config.get("model_providers")
    provider = providers.get(CODEX_BEDROCK_PROVIDER) if isinstance(providers, dict) else None
    if not isinstance(provider, dict) or provider.get("wire_api") != "responses":
        actual_wire_api = provider.get("wire_api") if isinstance(provider, dict) else None
        problems.append(f"Codex wire API {actual_wire_api!r} != 'responses'")
    aws = provider.get("aws") if isinstance(provider, dict) else None
    if not isinstance(aws, dict):
        problems.append(f"Codex config carries no {CODEX_BEDROCK_PROVIDER}.aws provider table")
    else:
        region = aws.get("region")
        if not isinstance(region, str) or not region:
            problems.append(f"Codex provider region must be non-empty, got {region!r}")
        elif expected_region is not None and region != expected_region:
            problems.append(f"Codex provider region {region!r} != expected {expected_region!r}")

    servers = config.get("mcp_servers")
    problems.extend(
        _verify_server_mapping(
            servers,
            include_companions=include_companions,
            expect_gco_env=expect_gco_env,
            gco_args=gco_args,
        )
    )
    if isinstance(servers, dict):
        for name, entry in sorted(servers.items()):
            if isinstance(entry, dict) and entry.get("enabled") is not True:
                problems.append(f"{name}: Codex MCP server must be enabled")
            if (
                isinstance(entry, dict)
                and entry.get("startup_timeout_sec") != CODEX_MCP_STARTUP_TIMEOUT_SECONDS
            ):
                problems.append(
                    f"{name}: Codex MCP startup timeout must be "
                    f"{CODEX_MCP_STARTUP_TIMEOUT_SECONDS} seconds"
                )
    return problems


def _normalize_opencode_servers(servers: Any) -> Any:
    """Project OpenCode's ``local`` MCP entries onto the shared launch-recipe shape.

    OpenCode stores the whole argv under ``command`` and the environment
    under ``environment``; the shared checks expect ``command``/``args``/
    ``env``. Non-mapping entries and non-list commands pass through so the
    shared checker reports them instead of this helper raising.
    """
    if not isinstance(servers, dict):
        return servers
    normalized: dict[str, Any] = {}
    for name, entry in servers.items():
        if not isinstance(entry, dict):
            normalized[name] = entry
            continue
        projected: dict[str, Any] = {}
        if "url" in entry:
            projected["url"] = entry["url"]
            if "command" in entry:
                projected["command"] = entry["command"]
            normalized[name] = projected
            continue
        argv = entry.get("command")
        if isinstance(argv, list) and argv and all(isinstance(item, str) for item in argv):
            projected["command"] = argv[0]
            projected["args"] = argv[1:]
        else:
            projected["command"] = argv if isinstance(argv, str) else None
            projected["args"] = None
        if "environment" in entry:
            projected["env"] = entry["environment"]
        normalized[name] = projected
    return normalized


def verify_opencode_config(  # noqa: C901 - predates the complexity limit
    config: dict[str, Any],
    include_companions: bool = True,
    expect_gco_env: dict[str, str] | None = None,
    gco_args: list[str] | None = None,
    expected_region: str | None = None,
    expected_small_model: str | None = None,
    expected_profile: str | None = None,
    forbid_profile: bool = False,
) -> list[str]:
    """Return every problem with OpenCode's generated JSON config (empty = valid).

    ``expected_small_model`` is the bare Bedrock model id the session pins for
    title generation; it defaults to the session model because GCO never lets
    OpenCode auto-pick a "cheaper" catalog model (see ``build_opencode_config``).

    The provider ``profile`` is only pinned when the environment carries no
    AWS credential source (see ``opencode_aws_profile``). ``forbid_profile``
    asserts it is absent — the shape a session with exported static keys must
    have, because a pinned profile makes the SDK skip those keys — while
    ``expected_profile`` asserts a specific pinned name.
    """
    problems: list[str] = []
    expected_model = get_default_opencode_model_id()
    expected_selector = f"{OPENCODE_BEDROCK_PROVIDER}/{expected_model}"
    if config.get("model") != expected_selector:
        problems.append(
            f"OpenCode model {config.get('model')!r} != shipped default {expected_selector!r}"
        )
    small_selector = f"{OPENCODE_BEDROCK_PROVIDER}/{expected_small_model or expected_model}"
    if config.get("small_model") != small_selector:
        problems.append(f"OpenCode small_model {config.get('small_model')!r} != {small_selector!r}")
    if config.get("autoupdate") is not False:
        problems.append("OpenCode auto-update must be disabled in the generated config")
    if config.get("share") != "disabled":
        problems.append(f"OpenCode share policy {config.get('share')!r} != 'disabled'")
    permission = config.get("permission")
    if not isinstance(permission, dict):
        problems.append("OpenCode config carries no permission mapping")
    else:
        for key, expected in sorted(OPENCODE_PERMISSION_FLOOR.items()):
            if permission.get(key) != expected:
                problems.append(
                    f"OpenCode permission {key!r} must be {expected!r}, got {permission.get(key)!r}"
                )

    providers = config.get("provider")
    provider = providers.get(OPENCODE_BEDROCK_PROVIDER) if isinstance(providers, dict) else None
    if not isinstance(provider, dict):
        problems.append(f"OpenCode config carries no provider.{OPENCODE_BEDROCK_PROVIDER} table")
    else:
        options = provider.get("options")
        if not isinstance(options, dict):
            problems.append(f"OpenCode provider.{OPENCODE_BEDROCK_PROVIDER} carries no options")
        else:
            region = options.get("region")
            if not isinstance(region, str) or not region:
                problems.append(f"OpenCode provider region must be non-empty, got {region!r}")
            elif expected_region is not None and region != expected_region:
                problems.append(
                    f"OpenCode provider region {region!r} != expected {expected_region!r}"
                )
            profile = options.get("profile")
            if forbid_profile:
                if "profile" in options:
                    problems.append(
                        f"OpenCode provider pins profile {profile!r}; with credentials in the "
                        "environment it must be omitted (the SDK would skip them otherwise)"
                    )
            elif expected_profile is not None:
                if profile != expected_profile:
                    problems.append(
                        f"OpenCode provider profile {profile!r} != expected {expected_profile!r}"
                    )
            elif "profile" in options and (not isinstance(profile, str) or not profile):
                problems.append(f"OpenCode provider profile must be non-empty, got {profile!r}")
        models = provider.get("models")
        if not isinstance(models, dict):
            problems.append("OpenCode provider carries no models declaration")
        else:
            for model_id in sorted({expected_model, expected_small_model or expected_model}):
                if not isinstance(models.get(model_id), dict):
                    problems.append(f"OpenCode provider does not declare model {model_id!r}")

    servers = config.get("mcp")
    problems.extend(
        _verify_server_mapping(
            _normalize_opencode_servers(servers),
            include_companions=include_companions,
            expect_gco_env=expect_gco_env,
            gco_args=gco_args,
        )
    )
    if isinstance(servers, dict):
        remote = remote_companions()
        for name, entry in sorted(servers.items()):
            if not isinstance(entry, dict):
                continue
            expected_type = "remote" if name in remote else "local"
            if entry.get("type") != expected_type:
                problems.append(f"{name}: OpenCode MCP server type must be {expected_type!r}")
            if entry.get("enabled") is not True:
                problems.append(f"{name}: OpenCode MCP server must be enabled")
            if entry.get("timeout") != OPENCODE_MCP_TIMEOUT_MS:
                problems.append(
                    f"{name}: OpenCode MCP timeout must be {OPENCODE_MCP_TIMEOUT_MS} ms"
                )
    return problems


def _engine_facts(engine: AutopilotEngine) -> tuple[str, str, list[str], str | None]:
    if engine is AutopilotEngine.CODEX:
        return (
            CODEX_VERSION,
            f"{CODEX_PACKAGE}@{CODEX_VERSION}",
            codex_install_command(),
            get_default_codex_reasoning_effort(),
        )
    if engine is AutopilotEngine.OPENCODE:
        return (
            OPENCODE_VERSION,
            f"{OPENCODE_PACKAGE}@{OPENCODE_VERSION}",
            opencode_install_command(),
            None,
        )
    return (
        CLAUDE_CODE_VERSION,
        f"{CLAUDE_CODE_PACKAGE}@{CLAUDE_CODE_VERSION}",
        claude_install_command(),
        None,
    )


def _default_model(engine: AutopilotEngine) -> str:
    if engine is AutopilotEngine.CODEX:
        return get_default_codex_model_id()
    if engine is AutopilotEngine.OPENCODE:
        return get_default_opencode_model_id()
    return get_default_claude_code_model_id()


def verify_plan(
    plan: dict[str, Any],
    claude_binary: str | None = None,
    *,
    engine: str | AutopilotEngine = AutopilotEngine.CLAUDE_CODE,
    codex_binary: str | None = None,
    opencode_binary: str | None = None,
) -> list[str]:
    """Return every problem with a JSON dry-run plan (empty = valid)."""
    resolved_engine = AutopilotEngine(engine)
    problems: list[str] = []
    _version, expected_pin, install_command, expected_reasoning = _engine_facts(resolved_engine)
    expected_model = _default_model(resolved_engine)

    if plan.get("engine") != resolved_engine.value:
        problems.append(f"plan engine {plan.get('engine')!r} != {resolved_engine.value!r}")
    if plan.get("model") != expected_model:
        problems.append(f"plan model {plan.get('model')!r} != shipped default {expected_model!r}")
    if plan.get("reasoning_effort") != expected_reasoning:
        problems.append(
            f"plan reasoning {plan.get('reasoning_effort')!r} != {expected_reasoning!r}"
        )
    if sorted(plan.get("mcp_servers", [])) != expected_servers():
        problems.append(
            f"plan servers {sorted(plan.get('mcp_servers', []))} != {expected_servers()}"
        )
    if plan.get("engine_pin") != expected_pin:
        problems.append(f"plan engine pin {plan.get('engine_pin')!r} != {expected_pin!r}")
    if plan.get("install_command") != " ".join(install_command):
        problems.append(
            "plan install command does not match the selected engine's production command"
        )

    binary_states = {
        AutopilotEngine.CLAUDE_CODE: claude_binary,
        AutopilotEngine.CODEX: codex_binary,
        AutopilotEngine.OPENCODE: opencode_binary,
    }
    binary_state = binary_states[resolved_engine]
    binary = plan.get("engine_binary")
    if binary_state == "absent" and binary is not None:
        problems.append(f"expected no {resolved_engine.value} binary, plan found {binary!r}")
    if binary_state == "present" and not binary:
        problems.append(f"expected an installed {resolved_engine.value} binary, plan detected none")

    selected_pin_field, selected_binary_field = _PLAN_ENGINE_FIELDS[resolved_engine]
    if plan.get(selected_pin_field) != expected_pin:
        problems.append(
            f"plan {selected_pin_field} {plan.get(selected_pin_field)!r} != {expected_pin!r}"
        )
    if plan.get(selected_binary_field) != binary:
        problems.append(f"plan {selected_binary_field} disagrees with engine_binary")
    for other_engine, (other_pin_field, other_binary_field) in _PLAN_ENGINE_FIELDS.items():
        if other_engine is resolved_engine:
            continue
        if plan.get(other_pin_field) is not None or plan.get(other_binary_field) is not None:
            problems.append(
                f"plan leaks selected-engine state into {other_pin_field}/{other_binary_field}"
            )

    # The public JSON formatter intentionally omits the large generated
    # configs; when an in-process caller supplies one, validate it too, and
    # make sure no engine carries another engine's document.
    for field, owner in _PLAN_GENERATED_CONFIG_FIELDS.items():
        rendered = plan.get(field)
        if rendered is None:
            continue
        if owner is not resolved_engine:
            problems.append(
                f"{resolved_engine.value} plan unexpectedly carries a {owner.value} config ({field})"
            )
        elif owner is AutopilotEngine.CODEX:
            if not isinstance(rendered, str):
                problems.append("Codex plan config must be TOML text when present")
            else:
                try:
                    codex_config = tomllib.loads(rendered)
                except tomllib.TOMLDecodeError as exc:
                    problems.append(f"Codex plan config is invalid TOML: {exc}")
                else:
                    problems.extend(
                        verify_codex_config(codex_config, expected_region=plan.get("region"))
                    )
        else:
            if not isinstance(rendered, dict):
                problems.append("OpenCode plan config must be a JSON object when present")
            else:
                problems.extend(
                    verify_opencode_config(
                        rendered,
                        expected_region=plan.get("region"),
                        expected_small_model=plan.get("small_fast_model"),
                    )
                )

    return problems


def _load_json(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as handle:
        payload: dict[str, Any] = json.load(handle)
    return payload


def _load_toml(path: str) -> dict[str, Any]:
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def _parse_env_pair(pair: str) -> tuple[str, str]:
    key, separator, value = pair.partition("=")
    if not separator or not key:
        raise argparse.ArgumentTypeError(f"--expect-gco-env expects KEY=VALUE, got {pair!r}")
    return key, value


def _add_engine_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--engine", choices=_ENGINE_CHOICES, default=AutopilotEngine.CLAUDE_CODE.value
    )


def _add_config_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path")
    parser.add_argument("--no-companions", action="store_true")
    parser.add_argument("--expect-gco-env", action="append", type=_parse_env_pair, default=None)
    parser.add_argument("--gco-args", action="append", default=None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("pin", "install-command", "default-model"):
        _add_engine_argument(sub.add_parser(name))
    sub.add_parser("expected-servers")

    config_parser = sub.add_parser("verify-config")
    _add_config_arguments(config_parser)

    codex_config_parser = sub.add_parser("verify-codex-config")
    _add_config_arguments(codex_config_parser)
    codex_config_parser.add_argument("--region", default=None)

    opencode_config_parser = sub.add_parser("verify-opencode-config")
    _add_config_arguments(opencode_config_parser)
    opencode_config_parser.add_argument("--region", default=None)
    opencode_config_parser.add_argument("--small-model", default=None)
    profile_group = opencode_config_parser.add_mutually_exclusive_group()
    profile_group.add_argument("--profile", default=None)
    profile_group.add_argument("--no-profile", action="store_true")

    plan_parser = sub.add_parser("verify-plan")
    plan_parser.add_argument("path")
    _add_engine_argument(plan_parser)
    plan_parser.add_argument("--claude-binary", choices=("present", "absent"), default=None)
    plan_parser.add_argument("--codex-binary", choices=("present", "absent"), default=None)
    plan_parser.add_argument("--opencode-binary", choices=("present", "absent"), default=None)

    args = parser.parse_args(argv)

    if args.command in {"pin", "install-command", "default-model"}:
        engine = AutopilotEngine(args.engine)
        version, _pin, install_command, _reasoning = _engine_facts(engine)
        if args.command == "pin":
            print(version)
        elif args.command == "install-command":
            print(" ".join(install_command))
        else:
            print(_default_model(engine))
        return 0
    if args.command == "expected-servers":
        print("\n".join(expected_servers()))
        return 0

    expect_gco_env = dict(args.expect_gco_env) if getattr(args, "expect_gco_env", None) else None
    if args.command == "verify-config":
        problems = verify_config(
            _load_json(args.path),
            include_companions=not args.no_companions,
            expect_gco_env=expect_gco_env,
            gco_args=args.gco_args,
        )
        label = "Claude config"
    elif args.command == "verify-codex-config":
        problems = verify_codex_config(
            _load_toml(args.path),
            include_companions=not args.no_companions,
            expect_gco_env=expect_gco_env,
            gco_args=args.gco_args,
            expected_region=args.region,
        )
        label = "Codex config"
    elif args.command == "verify-opencode-config":
        problems = verify_opencode_config(
            _load_json(args.path),
            include_companions=not args.no_companions,
            expect_gco_env=expect_gco_env,
            gco_args=args.gco_args,
            expected_region=args.region,
            expected_small_model=args.small_model,
            expected_profile=args.profile,
            forbid_profile=args.no_profile,
        )
        label = "OpenCode config"
    else:
        problems = verify_plan(
            _load_json(args.path),
            engine=args.engine,
            claude_binary=args.claude_binary,
            codex_binary=args.codex_binary,
            opencode_binary=args.opencode_binary,
        )
        label = f"{args.engine} plan"

    if problems:
        for problem in problems:
            print(f"ERROR: {problem}", file=sys.stderr)
        return 1
    print(f"autopilot {label} OK ({args.path})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
