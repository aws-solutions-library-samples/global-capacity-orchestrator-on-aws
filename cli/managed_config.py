"""Managed deployment-config engine: validated, atomic, audited cdk.json edits.

This module is the categorical answer to "add a CLI/MCP toggle for cdk.json
knob X" requests (issue #221). Instead of re-implementing read/validate/write
logic per knob, each externally manageable key registers a :class:`ManagedListKey`
(set-semantics list) or :class:`ManagedScalarKey` (single string value) and
every mutation flows through one engine that guarantees:

- **Resolution**: the target is the same ``cdk.json`` the CDK CLI would use
  (current directory upward), or an explicit caller-supplied path. Installed
  (``uvx`` / ``pip``) distributions resolve to read-only package data — the
  engine refuses those with an actionable message instead of half-working.
- **Validation of the result, not the starting state**: an edit is accepted
  iff the *resulting* configuration passes the same validators the CDK app
  applies at synth time (``gco/stacks/constants.py``). This deliberately
  allows repairing an already-broken config (e.g. removing a typo'd Region).
- **Idempotency**: re-adding a present value or removing an absent one is a
  reported no-op — no bytes are written, no timestamps churn.
- **Atomicity**: writes go through the same tmp-file + ``os.replace`` dance
  as the feature toggles in ``cli/stacks/feature_toggles.py``, preserving the
  file mode, so a crash can never leave a torn file.
- **Auditability**: every mutation attempt logs a structured line on the
  ``gco.cli.managed_config`` logger; MCP exposure adds ``@audit_logged`` on
  top of that.

Comment keys (``_comment_*``) and key order in ``cdk.json`` are preserved
because the engine round-trips the whole document through ``json.load`` and
:func:`cli.stacks.serialize_cdk_json`, the serializer the feature-toggle
writers use too: two-space indentation, non-ASCII text kept as UTF-8, and one
trailing newline.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gco.cdk_json_paths import working_directory_cdk_json
from gco.stacks.constants import (
    validated_deployment_partition,
    validated_regional_deployment_regions,
)

from .stacks import (
    ConfigMutationLockError,
    _atomic_write_bytes,
    serialize_cdk_json,
)
from .stacks import (
    _config_mutation_lock as _shared_config_mutation_lock,
)

logger = logging.getLogger("gco.cli.managed_config")

# Effective defaults mirror the reader contract in
# ``gco/config/config_loader.py::get_deployment_regions`` — validation of a
# candidate result must see the same effective document the CDK app will.
_DEFAULT_SCALAR_REGION = "us-east-2"
_DEFAULT_REGIONAL = ("us-east-1",)


class ManagedConfigError(RuntimeError):
    """A managed cdk.json edit was refused; the message says how to proceed."""


@dataclass(frozen=True)
class ChangeReport:
    """Uniform result of one managed mutation (including reported no-ops)."""

    key_id: str
    action: str  # "add" | "remove" | "set"
    value: str
    changed: bool
    old: tuple[str, ...] | str
    new: tuple[str, ...] | str
    config_path: Path

    @staticmethod
    def _render(side: tuple[str, ...] | str) -> str:
        return repr(list(side)) if isinstance(side, tuple) else repr(side)

    def summary(self) -> str:
        """One human line suitable for CLI output and audit trails."""
        if not self.changed:
            state = {
                "add": "already present",
                "remove": "not present",
                "set": "already the value",
            }[self.action]
            return f"{self.key_id}: no change ({self.value!r} {state})"
        return (
            f"{self.key_id}: {self.action} {self.value!r} "
            f"({self._render(self.old)} -> {self._render(self.new)}) in {self.config_path}"
        )


@dataclass(frozen=True)
class ManagedListKey:
    """Registry entry for a cdk.json context list managed with set semantics.

    ``validate_result`` receives the full parsed cdk.json document and the
    candidate value the list would hold after the edit; it must raise
    ``ValueError`` to reject. Validating in document context lets a key
    enforce cross-key invariants (the regional-Regions key checks the single
    partition constraint against the global/API/monitoring scalars).
    """

    key_id: str  # dotted id, e.g. "deployment_regions.regional"
    container: str  # context child object, e.g. "deployment_regions"
    leaf: str  # list key inside the container, e.g. "regional"
    description: str
    default: tuple[str, ...]
    validate_result: Callable[[dict[str, Any], tuple[str, ...]], None]


def _validate_regional_result(document: dict[str, Any], candidate: tuple[str, ...]) -> None:
    """Reject a regional-Regions candidate the CDK app would refuse at synth.

    Applies the exact synth-time validators: every entry must be an SDK-known
    CloudFormation Region and unique — and together with the effective
    global/api_gateway/monitoring scalars must resolve to one AWS partition.
    An empty candidate is valid: it describes a control-plane-only deployment
    (global, API Gateway, and monitoring stacks with no workload cluster).
    """
    validated_regional_deployment_regions(list(candidate))
    container = document.get("context", {}).get("deployment_regions", {})
    if not isinstance(container, dict):
        raise ValueError("context.deployment_regions must be a JSON object")
    scalars = tuple(
        container.get(scalar_key, _DEFAULT_SCALAR_REGION)
        for scalar_key in ("global", "api_gateway", "monitoring")
    )
    validated_deployment_partition((*scalars, *candidate))


@dataclass(frozen=True)
class ManagedScalarKey:
    """Registry entry for a single-valued cdk.json context string.

    Same contract as :class:`ManagedListKey` with scalar semantics:
    ``validate_result`` receives the full parsed document and the candidate
    string the key would hold after the edit, raising ``ValueError`` to
    reject. Setting the current value is a reported no-op.
    """

    key_id: str  # dotted id, e.g. "deployment_regions.global"
    container: str  # context child object, e.g. "deployment_regions"
    leaf: str  # string key inside the container, e.g. "global"
    description: str
    default: str
    validate_result: Callable[[dict[str, Any], str], None]
    nested: tuple[str, ...] = ()


def _effective_deployment_scalars(document: dict[str, Any]) -> dict[str, str]:
    """Return the effective global/api_gateway/monitoring scalar Regions."""
    container = document.get("context", {}).get("deployment_regions", {})
    if not isinstance(container, dict):
        raise ValueError("context.deployment_regions must be a JSON object")
    return {
        scalar_key: container.get(scalar_key, _DEFAULT_SCALAR_REGION)
        for scalar_key in ("global", "api_gateway", "monitoring")
    }


def _effective_regional(document: dict[str, Any]) -> tuple[str, ...]:
    """Return the effective workload-Region list (default when absent)."""
    container = document.get("context", {}).get("deployment_regions", {})
    if not isinstance(container, dict):
        raise ValueError("context.deployment_regions must be a JSON object")
    regional = container.get("regional", list(_DEFAULT_REGIONAL))
    if not isinstance(regional, list):
        raise ValueError("context.deployment_regions.regional must be a JSON array")
    return tuple(regional)


def _scalar_region_validator(role: str) -> Callable[[dict[str, Any], str], None]:
    """Build a validator for one deployment-region scalar (``role``).

    The candidate must be an SDK-known CloudFormation Region and the whole
    resulting topology (candidate + the other scalars + the workload list)
    must still resolve to one AWS partition — the same constraint synth
    enforces, applied to the result.
    """

    def _validate(document: dict[str, Any], candidate: str) -> None:
        scalars = _effective_deployment_scalars(document)
        scalars[role] = candidate
        validated_deployment_partition((*scalars.values(), *_effective_regional(document)))

    return _validate


def _bedrock_model_id_validator(key_id: str) -> Callable[[dict[str, Any], str], None]:
    """Mirror the reader contract in ``gco/bedrock.py``: a non-empty string.

    Model/inference-profile IDs are free-form by design (custom profiles,
    marketplace models); the runtime readers only require a non-empty
    string, so requiring more here would reject valid configurations. One
    factory serves both Bedrock model knobs so their contracts cannot drift.
    """

    def _validate(document: dict[str, Any], candidate: str) -> None:
        del document  # no cross-key invariants for these knobs
        if not candidate.strip():
            raise ValueError(f"{key_id} must be a non-empty string")
        if candidate != candidate.strip():
            raise ValueError(f"{key_id} must not have leading/trailing whitespace")

    return _validate


_CODEX_REASONING_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh"})


def _codex_reasoning_effort_validator(document: dict[str, Any], candidate: str) -> None:
    """Mirror the canonical Codex effort/object contract in ``gco.bedrock``."""
    if candidate not in _CODEX_REASONING_EFFORTS:
        supported = ", ".join(sorted(_CODEX_REASONING_EFFORTS))
        raise ValueError("bedrock.codex.reasoning_effort must be one of " + supported)

    bedrock = document.get("context", {}).get("bedrock")
    if bedrock is None:
        return
    if not isinstance(bedrock, dict):
        raise ValueError("context.bedrock must be a JSON object")
    codex = bedrock.get("codex")
    if codex is None:
        return
    if not isinstance(codex, dict):
        raise ValueError("context.bedrock.codex must be a JSON object")
    unexpected = sorted(set(codex) - {"reasoning_effort"})
    if unexpected:
        raise ValueError(
            "context.bedrock.codex must contain only 'reasoning_effort'; "
            f"unexpected keys: {', '.join(unexpected)}"
        )


#: The managed-key registry. New knobs register here instead of growing
#: bespoke read/validate/write code paths.
REGIONAL_DEPLOYMENT_REGIONS = ManagedListKey(
    key_id="deployment_regions.regional",
    container="deployment_regions",
    leaf="regional",
    description="Workload Regions that receive an EKS regional stack",
    default=_DEFAULT_REGIONAL,
    validate_result=_validate_regional_result,
)

#: The three control-plane region scalars, addressable by role name.
DEPLOYMENT_REGION_SCALARS: dict[str, ManagedScalarKey] = {
    role: ManagedScalarKey(
        key_id=f"deployment_regions.{role}",
        container="deployment_regions",
        leaf=role,
        description=description,
        default=_DEFAULT_SCALAR_REGION,
        validate_result=_scalar_region_validator(role),
    )
    for role, description in (
        ("global", "Region hosting partition-wide ECR/S3/DynamoDB and the SSM registry"),
        ("api_gateway", "Region hosting the API Gateway stack"),
        ("monitoring", "Region hosting the monitoring stack"),
    )
}

MISSION_DEFAULT_MODEL = ManagedScalarKey(
    key_id="bedrock.mission_default_model_id",
    container="bedrock",
    leaf="mission_default_model_id",
    description="Bedrock model/inference-profile ID Mission sampling uses by default",
    default="",  # the reader has no fallback: it requires the key when consulted
    validate_result=_bedrock_model_id_validator("bedrock.mission_default_model_id"),
)

CAPACITY_ADVISOR_DEFAULT_MODEL = ManagedScalarKey(
    key_id="bedrock.capacity_advisor_default_model_id",
    container="bedrock",
    leaf="capacity_advisor_default_model_id",
    description="Bedrock model/inference-profile ID the capacity advisor uses by default",
    default="",  # the reader has no fallback: it requires the key when consulted
    validate_result=_bedrock_model_id_validator("bedrock.capacity_advisor_default_model_id"),
)

CLAUDE_CODE_DEFAULT_MODEL = ManagedScalarKey(
    key_id="bedrock.claude_code_default_model_id",
    container="bedrock",
    leaf="claude_code_default_model_id",
    description="Bedrock model/inference-profile ID gco autopilot hands to Claude Code",
    default="",  # the reader has no fallback: it requires the key when consulted
    validate_result=_bedrock_model_id_validator("bedrock.claude_code_default_model_id"),
)

CODEX_DEFAULT_MODEL = ManagedScalarKey(
    key_id="bedrock.codex_default_model_id",
    container="bedrock",
    leaf="codex_default_model_id",
    description="Bedrock model/inference-profile ID gco autopilot hands to Codex",
    default="",  # the reader has no fallback: it requires the key when consulted
    validate_result=_bedrock_model_id_validator("bedrock.codex_default_model_id"),
)

CODEX_REASONING_EFFORT = ManagedScalarKey(
    key_id="bedrock.codex.reasoning_effort",
    container="bedrock",
    nested=("codex",),
    leaf="reasoning_effort",
    description="Canonical reasoning effort for the default Codex model",
    default="",  # the reader has no fallback: it requires the key when consulted
    validate_result=_codex_reasoning_effort_validator,
)

OPENCODE_DEFAULT_MODEL = ManagedScalarKey(
    key_id="bedrock.opencode_default_model_id",
    container="bedrock",
    leaf="opencode_default_model_id",
    description="Bedrock model/inference-profile ID gco autopilot hands to OpenCode",
    default="",  # the reader has no fallback: it requires the key when consulted
    validate_result=_bedrock_model_id_validator("bedrock.opencode_default_model_id"),
)


def _resolve_config_path(config_path: Path | str | None) -> Path:
    """Return the cdk.json to edit, refusing unusable resolutions early.

    An explicit ``config_path`` is used as given; otherwise the working
    directory's cdk.json, the one the stack manager deploys.
    """
    if config_path is not None:
        path = Path(config_path)
        if not path.is_file():
            raise ManagedConfigError(f"config path {path} does not exist or is not a file")
        return path
    found = working_directory_cdk_json()
    if not found.exists():
        raise ManagedConfigError(
            "cdk.json not found in the current directory. "
            "Run from a GCO checkout's root, or pass an explicit --config-path. "
            "Installed (uvx/pip) distributions do not carry a writable "
            "deployment config."
        )
    return found


def _require_writable(path: Path) -> None:
    """Refuse read-only targets (the installed-mode package-data case).

    The atomic write replaces the real file, symlinks resolved, from a
    temporary file created next to it, so that file's directory is the one
    that has to be writable.
    """
    real_path = path.resolve()
    parent_writable = os.access(real_path.parent, os.W_OK)
    file_writable = os.access(real_path, os.W_OK)
    if parent_writable and file_writable:
        return
    raise ManagedConfigError(
        f"{path} is not writable"
        f"{'' if parent_writable else ' (directory is read-only)'}. "
        "Installed (uvx/pip) distributions expose a read-only cdk.json; "
        "run from a writable GCO checkout or pass --config-path pointing "
        "at the deployment config you own."
    )


@contextmanager
def _config_mutation_lock(path: Path) -> Iterator[None]:
    """Translate shared-lock failures into this module's public error type."""
    try:
        with _shared_config_mutation_lock(path):
            yield
    except ConfigMutationLockError as exc:
        raise ManagedConfigError(str(exc)) from exc


def _load_document(path: Path) -> dict[str, Any]:
    """Parse the target document."""
    raw = path.read_bytes()
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManagedConfigError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(document, dict) or not isinstance(document.get("context"), dict):
        raise ManagedConfigError(
            f"{path} does not look like a GCO cdk.json (missing a 'context' object); "
            "refusing to edit it"
        )
    return document


def _write_document(path: Path, document: dict[str, Any]) -> None:
    """Serialize with the feature toggles' shared serializer, atomically.

    :func:`cli.stacks.serialize_cdk_json` keeps insertion order, so
    ``_comment_*`` keys stay in place, and keeps the em dashes and other
    non-ASCII characters inside those comments as UTF-8 rather than rewriting
    them to ``\\uXXXX`` escapes. Without that, adding one Region would rewrite
    every documented block in the file and bury the real change in hundreds of
    lines of encoding churn.
    """
    _atomic_write_bytes(path, serialize_cdk_json(document), mode=stat.S_IMODE(path.stat().st_mode))


def _current_values(document: dict[str, Any], key: ManagedListKey) -> tuple[str, ...]:
    """Return the configured list, or the effective default when absent."""
    container = document["context"].get(key.container)
    if container is None:
        return key.default
    if not isinstance(container, dict):
        raise ManagedConfigError(
            f"context.{key.container} must be a JSON object, found {type(container).__name__}"
        )
    values = container.get(key.leaf)
    if values is None:
        return key.default
    if not isinstance(values, list):
        raise ManagedConfigError(
            f"context.{key.container}.{key.leaf} must be a JSON array, "
            f"found {type(values).__name__}"
        )
    return tuple(values)


def _apply(
    key: ManagedListKey,
    action: str,
    value: str,
    config_path: Path | str | None,
) -> ChangeReport:
    """Shared add/remove core: resolve, lock, load, validate, and write."""
    path = _resolve_config_path(config_path)
    with _config_mutation_lock(path):
        document = _load_document(path)
        old = _current_values(document, key)

        if action == "add":
            changed = value not in old
            candidate = (*old, value) if changed else old
        else:
            changed = value in old
            candidate = tuple(entry for entry in old if entry != value) if changed else old

        if not changed:
            report = ChangeReport(key.key_id, action, value, False, old, old, path)
            logger.info(
                "managed-config no-op: key=%s action=%s value=%s path=%s",
                key.key_id,
                action,
                value,
                path,
            )
            return report

        try:
            key.validate_result(document, candidate)
        except ValueError as exc:
            logger.warning(
                "managed-config refused: key=%s action=%s value=%s path=%s reason=%s",
                key.key_id,
                action,
                value,
                path,
                exc,
            )
            raise ManagedConfigError(f"refusing to update {key.key_id}: {exc}") from exc

        _require_writable(path)
        # Materialize only what this key manages; absent sibling scalars keep
        # falling through to the reader defaults instead of being frozen into
        # the file by an unrelated edit.
        container = document["context"].setdefault(key.container, {})
        container[key.leaf] = list(candidate)
        _write_document(path, document)

        report = ChangeReport(key.key_id, action, value, True, old, candidate, path)
        logger.info(
            "managed-config write: key=%s action=%s value=%s old=%s new=%s path=%s",
            key.key_id,
            action,
            value,
            list(old),
            list(candidate),
            path,
        )
        return report


def managed_list_add(
    key: ManagedListKey, value: str, *, config_path: Path | str | None = None
) -> ChangeReport:
    """Add ``value`` to a managed list if absent; validated and atomic."""
    return _apply(key, "add", value, config_path)


def managed_list_remove(
    key: ManagedListKey, value: str, *, config_path: Path | str | None = None
) -> ChangeReport:
    """Remove ``value`` from a managed list if present; validated and atomic."""
    return _apply(key, "remove", value, config_path)


def _scalar_container(
    document: dict[str, Any],
    key: ManagedScalarKey,
    *,
    materialize: bool = False,
) -> dict[str, Any] | None:
    """Resolve (and optionally create) a scalar key's nested object path."""
    context = document["context"]
    container = context.get(key.container)
    path_parts = ["context", key.container]
    if container is None:
        if not materialize:
            return None
        container = {}
        context[key.container] = container
    if not isinstance(container, dict):
        path = ".".join(path_parts)
        raise ManagedConfigError(f"{path} must be a JSON object, found {type(container).__name__}")

    for segment in key.nested:
        path_parts.append(segment)
        child = container.get(segment)
        if child is None:
            if not materialize:
                return None
            child = {}
            container[segment] = child
        if not isinstance(child, dict):
            path = ".".join(path_parts)
            raise ManagedConfigError(f"{path} must be a JSON object, found {type(child).__name__}")
        container = child
    return container


def _current_scalar(document: dict[str, Any], key: ManagedScalarKey) -> str:
    """Return the configured scalar, or the effective default when absent."""
    container = _scalar_container(document, key)
    if container is None:
        return key.default
    value = container.get(key.leaf)
    if value is None:
        return key.default
    if not isinstance(value, str):
        dotted_path = ".".join(("context", key.container, *key.nested, key.leaf))
        raise ManagedConfigError(
            f"{dotted_path} must be a JSON string, found {type(value).__name__}"
        )
    return value


def managed_scalar_set(
    key: ManagedScalarKey, value: str, *, config_path: Path | str | None = None
) -> ChangeReport:
    """Set a managed scalar; validated, atomic, and a no-op when unchanged."""
    path = _resolve_config_path(config_path)
    with _config_mutation_lock(path):
        document = _load_document(path)
        old = _current_scalar(document, key)

        try:
            key.validate_result(document, value)
        except ValueError as exc:
            logger.warning(
                "managed-config refused: key=%s action=set value=%s path=%s reason=%s",
                key.key_id,
                value,
                path,
                exc,
            )
            raise ManagedConfigError(f"refusing to update {key.key_id}: {exc}") from exc

        if value == old:
            report = ChangeReport(key.key_id, "set", value, False, old, old, path)
            logger.info(
                "managed-config no-op: key=%s action=set value=%s path=%s",
                key.key_id,
                value,
                path,
            )
            return report

        _require_writable(path)
        # Materialize only the target path; all outer and sibling settings
        # retain their current state / reader defaults.
        container = _scalar_container(document, key, materialize=True)
        if container is None:  # pragma: no cover - materialize guarantees an object
            raise ManagedConfigError(f"unable to materialize {key.key_id}")
        container[key.leaf] = value
        _write_document(path, document)

        report = ChangeReport(key.key_id, "set", value, True, old, value, path)
        logger.info(
            "managed-config write: key=%s action=set value=%s old=%s new=%s path=%s",
            key.key_id,
            value,
            old,
            value,
            path,
        )
        return report


# ---------------------------------------------------------------------------
# Deployment-region veneers (domain-named entry points used by the CLI; the
# MCP tools shell to the CLI commands, matching every other gated tool).
# ---------------------------------------------------------------------------


def get_deployment_regions_status(*, config_path: Path | str | None = None) -> dict[str, Any]:
    """Return the effective deployment-region topology plus its partition.

    Works on broken configurations too (this is the diagnosis entry point):
    when the topology fails validation, ``partition`` is ``None`` and
    ``partition_error`` carries the validator message.
    """
    path = _resolve_config_path(config_path)
    document = _load_document(path)
    container_key = REGIONAL_DEPLOYMENT_REGIONS.container
    container = document["context"].get(container_key)
    if container is None:
        container = {}
    if not isinstance(container, dict):
        raise ManagedConfigError(f"context.{container_key} must be a JSON object")
    regional = _current_values(document, REGIONAL_DEPLOYMENT_REGIONS)
    status: dict[str, Any] = {
        "config_path": str(path),
        "global": container.get("global", _DEFAULT_SCALAR_REGION),
        "api_gateway": container.get("api_gateway", _DEFAULT_SCALAR_REGION),
        "monitoring": container.get("monitoring", _DEFAULT_SCALAR_REGION),
        "regional": list(regional),
    }
    try:
        _validate_regional_result(document, regional)
        status["partition"] = validated_deployment_partition(
            (status["global"], status["api_gateway"], status["monitoring"], *regional)
        )
    except ValueError as exc:
        status["partition"] = None
        status["partition_error"] = str(exc)
    return status


def add_deployment_region(region: str, *, config_path: Path | str | None = None) -> ChangeReport:
    """Add a workload Region to ``deployment_regions.regional``."""
    return managed_list_add(REGIONAL_DEPLOYMENT_REGIONS, region, config_path=config_path)


def remove_deployment_region(region: str, *, config_path: Path | str | None = None) -> ChangeReport:
    """Remove a workload Region from ``deployment_regions.regional``."""
    return managed_list_remove(REGIONAL_DEPLOYMENT_REGIONS, region, config_path=config_path)


def set_deployment_region_role(
    role: str, region: str, *, config_path: Path | str | None = None
) -> ChangeReport:
    """Set one control-plane region scalar (``global``/``api_gateway``/``monitoring``)."""
    key = DEPLOYMENT_REGION_SCALARS.get(role)
    if key is None:
        raise ManagedConfigError(
            f"unknown deployment-region role {role!r}; "
            f"expected one of {sorted(DEPLOYMENT_REGION_SCALARS)}"
        )
    return managed_scalar_set(key, region, config_path=config_path)


def get_bedrock_model_status(*, config_path: Path | str | None = None) -> dict[str, Any]:
    """Return every managed Bedrock model/reasoning default and its path."""
    path = _resolve_config_path(config_path)
    document = _load_document(path)
    return {
        "config_path": str(path),
        "mission_default_model_id": _current_scalar(document, MISSION_DEFAULT_MODEL),
        "capacity_advisor_default_model_id": _current_scalar(
            document, CAPACITY_ADVISOR_DEFAULT_MODEL
        ),
        "claude_code_default_model_id": _current_scalar(document, CLAUDE_CODE_DEFAULT_MODEL),
        "codex_default_model_id": _current_scalar(document, CODEX_DEFAULT_MODEL),
        "codex_reasoning_effort": _current_scalar(document, CODEX_REASONING_EFFORT),
        "opencode_default_model_id": _current_scalar(document, OPENCODE_DEFAULT_MODEL),
    }


def set_mission_default_model(
    model_id: str, *, config_path: Path | str | None = None
) -> ChangeReport:
    """Set ``bedrock.mission_default_model_id`` (Mission sampling model default)."""
    return managed_scalar_set(MISSION_DEFAULT_MODEL, model_id, config_path=config_path)


def set_capacity_advisor_default_model(
    model_id: str, *, config_path: Path | str | None = None
) -> ChangeReport:
    """Set ``bedrock.capacity_advisor_default_model_id`` (capacity-advisor model default)."""
    return managed_scalar_set(CAPACITY_ADVISOR_DEFAULT_MODEL, model_id, config_path=config_path)


def set_claude_code_default_model(
    model_id: str, *, config_path: Path | str | None = None
) -> ChangeReport:
    """Set ``bedrock.claude_code_default_model_id`` (Claude session model)."""
    return managed_scalar_set(CLAUDE_CODE_DEFAULT_MODEL, model_id, config_path=config_path)


def set_codex_default_model(
    model_id: str, *, config_path: Path | str | None = None
) -> ChangeReport:
    """Set ``bedrock.codex_default_model_id`` (Codex session model)."""
    return managed_scalar_set(CODEX_DEFAULT_MODEL, model_id, config_path=config_path)


def set_codex_reasoning_effort(
    reasoning_effort: str, *, config_path: Path | str | None = None
) -> ChangeReport:
    """Set ``bedrock.codex.reasoning_effort`` for the canonical Codex model."""
    return managed_scalar_set(
        CODEX_REASONING_EFFORT,
        reasoning_effort,
        config_path=config_path,
    )


def set_opencode_default_model(
    model_id: str, *, config_path: Path | str | None = None
) -> ChangeReport:
    """Set ``bedrock.opencode_default_model_id`` (OpenCode session model)."""
    return managed_scalar_set(OPENCODE_DEFAULT_MODEL, model_id, config_path=config_path)
