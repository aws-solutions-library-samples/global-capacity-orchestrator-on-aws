"""Serializable run, checkpoint, action, and report models."""

from __future__ import annotations

import copy
import json
import os
import re
import time
import traceback as traceback_module
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any, ClassVar, Literal, cast

from .artifact_io import (
    MODEL_REPOSITORIES_DIRNAME,
    atomic_write_text,
    ensure_private_directory,
    ensure_private_run_directory,
)
from .artifact_io import (
    REPORT_FILENAMES as _REPORT_FILENAMES,
)
from .artifact_io import (
    read_private_text as _read_private_text,
)
from .inference_contract import (
    DECISIONS_PATH,
    DECISIONS_QUESTIONS,
    INFERENCE_OWNER_LABEL,
    MOONCAKE_CONFIG_DIGEST_ANNOTATION,
    MOONCAKE_STORE_RECONFIGURED_LOCAL_BUFFER_BYTES,
    STRUCTURED_DECISION_PATH,
    STRUCTURED_DECISION_QUESTIONS,
    TRITON_INPUT_DATA,
    TRITON_MODEL_NAME,
    TRITON_MODEL_VERSION,
    EndpointRole,
    Framework,
    InferenceRuntimeSpec,
    expected_endpoint_count,
    inference_decisions_body,
    inference_deploy_extra_args,
    inference_framework_env,
    inference_health_path,
    inference_identity_fields,
    inference_mooncake_block,
    inference_request_body,
    inference_structured_decision_body,
    validate_inference_settings,
    write_triton_model_repository,
)
from .json_utils import loads_without_duplicate_keys

__all__ = [
    "DECISIONS_PATH",
    "DECISIONS_QUESTIONS",
    "INFERENCE_OWNER_LABEL",
    "MODEL_REPOSITORIES_DIRNAME",
    "MOONCAKE_CONFIG_DIGEST_ANNOTATION",
    "MOONCAKE_STORE_RECONFIGURED_LOCAL_BUFFER_BYTES",
    "STRUCTURED_DECISION_PATH",
    "STRUCTURED_DECISION_QUESTIONS",
    "TRITON_INPUT_DATA",
    "TRITON_MODEL_NAME",
    "TRITON_MODEL_VERSION",
    "ActionFailure",
    "ActionResult",
    "EndpointRole",
    "Framework",
    "InferenceRuntimeSpec",
    "RunCheckpoint",
    "RunContext",
    "RunSettings",
    "ValidationReport",
    "atomic_write_json",
    "atomic_write_text",
    "ensure_private_directory",
    "ensure_private_run_directory",
    "utc_now",
    "write_triton_model_repository",
]

SCHEMA_VERSION = 2
ActionStatus = Literal["passed", "failed", "skipped"]

_LIVE_VALIDATION_DISABLE_EFS_BACKUPS_CONTEXT = "gco_live_validation_disable_efs_automatic_backups"


def utc_now() -> str:
    """Return an RFC 3339-compatible UTC timestamp."""
    return datetime.now(UTC).isoformat()


class ActionFailure(RuntimeError):
    """An action failure that keeps the evidence gathered before it failed.

    The runner records ``details`` on the failed :class:`ActionResult`, so the
    report carries what a passing run would have returned (for example every
    example's result) instead of an empty object. The mapping is deep-copied:
    callers often raise with a structure that also lives in ``checkpoint.state``.
    """

    def __init__(self, message: str, details: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.details: dict[str, Any] = copy.deepcopy(dict(details))


def to_jsonable(value: Any) -> Any:
    """Convert report values to stable JSON-compatible primitives."""
    if is_dataclass(value) and not isinstance(value, type):
        return to_jsonable(asdict(value))
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(to_jsonable(item) for item in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def atomic_write_json(path: Path, value: Any) -> None:
    """Atomically persist owner-only JSON inside a validated private directory."""
    content = json.dumps(to_jsonable(value), indent=2, sort_keys=True) + "\n"
    atomic_write_text(path, content)


@dataclass(frozen=True)
class RunSettings:
    """Immutable operator inputs for one live validation run."""

    #: Whether this harness may record and honor run-tag adoption authority
    #: for stacks (``ownership/stacks.py``). Only the upgrade harness, whose
    #: stacks are deployed by a ``gco`` subprocess rather than change sets the
    #: harness prepares, opts in; a class attribute, so no flag can enable it.
    allows_run_tag_adoption: ClassVar[bool] = False

    run_id: str
    repo_root: Path
    report_dir: Path
    checkpoint_path: Path
    expected_account: str
    expected_sha: str
    expected_branch: str
    profile: str
    requested_actions: tuple[str, ...]
    protected_stack_names: tuple[str, ...] = ("CDKToolkit", "GCOGitHubOIDCStack")
    max_workers: int = 4
    job_timeout_seconds: int = 1800
    queue_timeout_seconds: int = 900
    poll_interval_seconds: int = 10
    destroy_attempts: int = 3
    destroy_retry_delay_seconds: int = 30
    confirm_kms_key_deletion: bool = False
    resume: bool = False
    #: Free-space floor (GiB) preflight enforces on the checkout, the report
    #: directory, and the home volume before ``deploy`` builds container
    #: images. A host that runs out of space mid-deploy fails the image
    #: build, then fails to persist the checkpoint, which also aborts the
    #: guaranteed cleanup — so the floor is checked before anything is
    #: created. ``0`` disables the check.
    min_free_disk_gib: int = 20
    #: Off-by-default schedulers force-enabled for this run's deploy (threaded
    #: to CDK as the ``helm_enabled_overrides`` context; see the ``schedulers``
    #: action). Part of the resume identity: a resumed run must deploy and
    #: validate the same chart set it started with.
    optional_schedulers: tuple[str, ...] = ()
    #: Canonical JSON of the ``eks_capabilities_overrides`` CDK context this
    #: run deploys with (``--eks-capabilities``; see the ``eks-capabilities``
    #: action), or ``""`` for none. Part of the resume identity (through
    #: ``extra_cdk_context``) like the scheduler overrides.
    eks_capabilities_overrides_json: str = ""
    #: Canonical JSON of the ``tracing_overrides`` CDK context (deep-merged
    #: over cdk.json ``tracing``), or ``""`` for none. The release entry point
    #: always sets ``{"sample_ratio":1.0}`` so the ``tracing`` action finds a
    #: span for every request it drives; part of the resume identity.
    tracing_overrides_json: str = ""
    #: Canonical JSON of the ``pcs_overrides`` CDK context (deep-merged over
    #: cdk.json ``pcs``), or ``""`` for none. The release entry point always
    #: turns the AWS PCS backend on in managed mode with its metrics scrape
    #: (``checks/pcs.py``) so the ``schedulers`` action proves it; part of
    #: the resume identity.
    pcs_overrides_json: str = ""
    #: Canonical JSON of the ``hyperpod_overrides`` CDK context (deep-merged
    #: over cdk.json ``hyperpod``), or ``""`` for none. The release entry
    #: point always turns the SageMaker HyperPod backend on with one small
    #: GPU instance group (``checks/hyperpod.py``) so the ``hyperpod`` action
    #: proves the node joins and runs work; part of the resume identity.
    hyperpod_overrides_json: str = ""
    #: Canonical JSON of the ``analytics_environment_overrides`` CDK context
    #: (deep-merged over cdk.json ``analytics_environment``), or ``""`` for
    #: none. The release entry point always turns the analytics environment
    #: on (``checks/analytics.py``) so the ``analytics`` action proves it; the
    #: override adds the ``<project>-analytics`` stack to ``cdk list``, so the
    #: run's teardown must carry it too. Part of the resume identity.
    analytics_overrides_json: str = ""
    #: The EKS minor this run deploys the regional clusters at
    #: (``--kubernetes-version``), threaded to CDK as the ``kubernetes_version``
    #: context in place of cdk.json's, or ``""`` to deploy cdk.json's minor. A
    #: feature the run turns on can trail EKS — SageMaker HyperPod publishes
    #: its node AMI per minor, after the minor ships — and the override lets
    #: the run prove that feature on the newest minor it supports without
    #: moving the checked-in default. The ``topology`` action compares the
    #: deployed clusters against this minor; part of the resume identity.
    kubernetes_version_override: str = ""

    # First-class inference action contract. ``inference_enabled`` is explicit
    # because sibling harnesses reuse RunSettings with their own ``all`` action.
    inference_enabled: bool = False
    selected_region: str = ""
    inference_runtimes: tuple[InferenceRuntimeSpec, ...] = ()
    request_prompt: str = "Reply with a short deterministic validation response."
    request_max_tokens: int = 8
    namespace: str = "gco-inference"
    health_path: str = "/health"
    #: GPUs each endpoint replica requests. Never 0: the matrix's runtimes
    #: (the vLLM and SGLang GPU images, Triton) need the device, and a pod
    #: that requests no ``nvidia.com/gpu`` never has it mounted, however
    #: GPU-shaped the node it lands on. Two release runs spent ~40 minutes
    #: each on a g4dn.xlarge watching vLLM fail to infer a device type
    #: before this default and ``validate_inference_settings`` said so.
    gpu_count: int = 1
    baseline_replicas: int = 1
    autoscale_initial_replicas: int = 1
    hpa_min_replicas: int = 2
    hpa_max_replicas: int = 2
    hpa_cpu_target: int = 70
    #: Scenarios in the matrix. ``None`` derives it from the runtimes (every
    #: role of every runtime); an explicit value must match, so a checkpoint
    #: or caller that still assumes the old four-scenario matrix fails loudly.
    endpoint_count: int | None = None
    proxy_tls_cpu_request: str = "100m"
    proxy_tls_cpu_target: int = 70
    command_timeout_seconds: int = 300
    readiness_timeout_seconds: int = 1800
    hpa_timeout_seconds: int = 900
    deletion_timeout_seconds: int = 900
    monitor_interval_seconds: int = 15
    hpa_stability_intervals: int = 2
    consent: bool = False

    def __post_init__(self) -> None:
        """Normalize output paths and validate the selected action contracts."""
        report_dir = Path(os.path.abspath(os.fspath(self.report_dir)))
        checkpoint_path = Path(os.path.abspath(os.fspath(self.checkpoint_path)))
        object.__setattr__(self, "report_dir", report_dir)
        object.__setattr__(self, "checkpoint_path", checkpoint_path)
        if checkpoint_path.parent != report_dir:
            raise ValueError("Checkpoint must be a direct child of the report directory")
        if checkpoint_path.name in _REPORT_FILENAMES:
            raise ValueError(
                f"Checkpoint filename is reserved for a validation report: {checkpoint_path.name}"
            )
        if self.inference_enabled:
            if self.endpoint_count is None:
                object.__setattr__(
                    self, "endpoint_count", expected_endpoint_count(self.inference_runtimes)
                )
            validate_inference_settings(self)

    def request_body(self, runtime: InferenceRuntimeSpec) -> dict[str, Any]:
        """Return the deterministic body for one runtime in the matrix."""
        return inference_request_body(self, runtime)

    @staticmethod
    def structured_decision_body(runtime: InferenceRuntimeSpec) -> dict[str, Any]:
        """Return the ``/v1/systemone`` body the vLLM baseline scenario sends."""
        return inference_structured_decision_body(runtime)

    @staticmethod
    def decisions_body(runtime: InferenceRuntimeSpec) -> dict[str, Any]:
        """Return the ``/v1/decisions`` body the vLLM baseline scenario sends next."""
        return inference_decisions_body(runtime)

    @staticmethod
    def framework_env(runtime: InferenceRuntimeSpec) -> dict[str, str]:
        return inference_framework_env(runtime)

    @staticmethod
    def deploy_extra_args(
        runtime: InferenceRuntimeSpec, *, endpoint_name: str = "<endpoint>"
    ) -> tuple[str, ...]:
        return inference_deploy_extra_args(runtime, endpoint_name=endpoint_name)

    def runtime_health_path(self, runtime: InferenceRuntimeSpec) -> str:
        """The readiness path the deploy probes for ``runtime``."""
        return inference_health_path(self, runtime)

    @staticmethod
    def mooncake_block(role: EndpointRole, *, reconfigured: bool = False) -> dict[str, Any] | None:
        """The ``spec.mooncake`` block a scenario persists, or ``None``."""
        return inference_mooncake_block(role, reconfigured=reconfigured)

    @property
    def kubeconfig_path(self) -> Path:
        """Return the isolated kubeconfig path without touching the filesystem."""
        return self.report_dir / "kubeconfig"

    def _inference_identity_fields(self) -> dict[str, Any]:
        return inference_identity_fields(self)

    def extra_cdk_context(self) -> dict[str, str]:
        """Extra ``--context`` pairs every CDK invocation of this run must carry."""
        context = {_LIVE_VALIDATION_DISABLE_EFS_BACKUPS_CONTEXT: "true"}
        if self.optional_schedulers:
            context["helm_enabled_overrides"] = ",".join(self.optional_schedulers)
        if self.eks_capabilities_overrides_json:
            context["eks_capabilities_overrides"] = self.eks_capabilities_overrides_json
        if self.tracing_overrides_json:
            context["tracing_overrides"] = self.tracing_overrides_json
        if self.pcs_overrides_json:
            context["pcs_overrides"] = self.pcs_overrides_json
        if self.hyperpod_overrides_json:
            context["hyperpod_overrides"] = self.hyperpod_overrides_json
        if self.analytics_overrides_json:
            context["analytics_environment_overrides"] = self.analytics_overrides_json
        if self.kubernetes_version_override:
            context["kubernetes_version"] = self.kubernetes_version_override
        return context

    def identity(self) -> dict[str, Any]:
        """Return fields that must remain identical across resume attempts."""
        identity = {
            "run_id": self.run_id,
            "repo_root": str(self.repo_root.resolve()),
            "expected_account": self.expected_account,
            "expected_sha": self.expected_sha,
            "expected_branch": self.expected_branch,
            "profile": self.profile,
            "requested_actions": list(self.requested_actions),
            "protected_stack_names": list(self.protected_stack_names),
            "confirm_kms_key_deletion": self.confirm_kms_key_deletion,
            "optional_schedulers": list(self.optional_schedulers),
            "extra_cdk_context": self.extra_cdk_context(),
        }
        if self.inference_enabled:
            identity["inference"] = self._inference_identity_fields()
        return identity


@dataclass
class ActionResult:
    """One action's durable report entry."""

    name: str
    description: str
    status: ActionStatus
    started_at: str
    ended_at: str
    duration_seconds: float
    details: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    traceback: str | None = None

    @classmethod
    def passed(
        cls,
        *,
        name: str,
        description: str,
        started_at: str,
        started_monotonic: float,
        ended_monotonic: float,
        details: dict[str, Any] | None = None,
    ) -> ActionResult:
        return cls(
            name=name,
            description=description,
            status="passed",
            started_at=started_at,
            ended_at=utc_now(),
            duration_seconds=round(ended_monotonic - started_monotonic, 3),
            details=details or {},
        )

    @classmethod
    def failed(
        cls,
        *,
        name: str,
        description: str,
        started_at: str,
        started_monotonic: float,
        ended_monotonic: float,
        error: BaseException,
        details: dict[str, Any] | None = None,
    ) -> ActionResult:
        return cls(
            name=name,
            description=description,
            status="failed",
            started_at=started_at,
            ended_at=utc_now(),
            duration_seconds=round(ended_monotonic - started_monotonic, 3),
            details=details or {},
            error=f"{type(error).__name__}: {error}",
            traceback="".join(
                traceback_module.format_exception(type(error), error, error.__traceback__)
            ),
        )

    @classmethod
    def from_dict(cls, value: Any) -> ActionResult:
        """Rebuild a result exactly as the checkpoint wrote it; raise on anything else."""
        if not isinstance(value, dict):
            raise ValueError("an action result must be an object")
        missing = sorted(_ACTION_RESULT_FIELDS - set(value))
        if missing:
            raise ValueError("missing " + ", ".join(missing))
        for key in ("name", "description", "started_at", "ended_at"):
            if not isinstance(value[key], str):
                raise ValueError(f"{key} must be a string")
        if value["status"] not in ("passed", "failed", "skipped"):
            raise ValueError(f"status {value['status']!r} is not passed, failed or skipped")
        duration = value["duration_seconds"]
        if isinstance(duration, bool) or not isinstance(duration, int | float):
            raise ValueError("duration_seconds must be a number")
        if not isinstance(value["details"], dict):
            raise ValueError("details must be an object")
        for key in ("error", "traceback"):
            if value[key] is not None and not isinstance(value[key], str):
                raise ValueError(f"{key} must be a string or null")
        return cls(
            name=value["name"],
            description=value["description"],
            status=value["status"],
            started_at=value["started_at"],
            ended_at=value["ended_at"],
            duration_seconds=float(duration),
            details=dict(value["details"]),
            error=value["error"],
            traceback=value["traceback"],
        )


#: Every field :class:`ActionResult` serializes; a checkpoint entry lacking one is corrupt.
_ACTION_RESULT_FIELDS = frozenset(
    {
        "name",
        "description",
        "status",
        "started_at",
        "ended_at",
        "duration_seconds",
        "details",
        "error",
        "traceback",
    }
)


#: Every field :class:`RunCheckpoint` serializes; a checkpoint lacking one is corrupt.
_CHECKPOINT_FIELDS = frozenset(
    {
        "identity",
        "created_at",
        "updated_at",
        "completed_actions",
        "action_results",
        "deployment_attempted",
        "destroyed",
        "baseline",
        "state",
        "schema_version",
    }
)


def _checkpoint_problem(raw: dict[str, Any]) -> str | None:
    """What makes ``raw`` other than a checkpoint :meth:`RunCheckpoint.to_dict` wrote."""
    missing = sorted(_CHECKPOINT_FIELDS - set(raw))
    if missing:
        return "missing " + ", ".join(missing)
    if not isinstance(raw["identity"], dict):
        return "identity must be an object"
    for key in ("created_at", "updated_at"):
        if not isinstance(raw[key], str) or not raw[key]:
            return f"{key} must be a non-empty string"
    completed = raw["completed_actions"]
    if not isinstance(completed, list) or any(not isinstance(item, str) for item in completed):
        return "completed_actions must be a list of action names"
    for key in ("deployment_attempted", "destroyed"):
        if not isinstance(raw[key], bool):
            return f"{key} must be true or false"
    if raw["baseline"] is not None and not isinstance(raw["baseline"], dict):
        return "baseline must be an object or null"
    results = raw["action_results"]
    for name, value in results.items():
        try:
            result = ActionResult.from_dict(value)
        except ValueError as exc:
            return f"action_results.{name} is invalid ({exc})"
        if result.name != name:
            return f"action_results.{name} names another action, {result.name}"
    for name in completed:
        result_value = results.get(name)
        if not isinstance(result_value, dict) or result_value.get("status") != "passed":
            return f"{name} is completed without a passed result"
    return None


@dataclass
class RunCheckpoint:
    """Crash-safe state used to resume and prove resource ownership."""

    identity: dict[str, Any]
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    completed_actions: list[str] = field(default_factory=list)
    action_results: dict[str, ActionResult] = field(default_factory=dict)
    deployment_attempted: bool = False
    destroyed: bool = False
    baseline: dict[str, Any] | None = None
    state: dict[str, Any] = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        self.updated_at = utc_now()
        serialized = to_jsonable(self)
        if not isinstance(serialized, dict):
            raise TypeError("RunCheckpoint did not serialize to an object")
        return serialized

    @classmethod
    def from_path(cls, path: Path) -> RunCheckpoint:
        try:
            checkpoint_text = _read_private_text(path)
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Unable to read checkpoint {path}: {exc}") from exc
        try:
            raw = loads_without_duplicate_keys(checkpoint_text)
        except ValueError as exc:
            raise ValueError(f"Unable to read checkpoint {path}: {exc}") from exc
        if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"Checkpoint {path} does not use supported schema {SCHEMA_VERSION}")
        if "action_results" in raw and not isinstance(raw["action_results"], dict):
            raise ValueError(f"Checkpoint {path} has invalid action_results")
        if "state" in raw and not isinstance(raw["state"], dict):
            raise ValueError(f"Checkpoint {path} state must be an object")
        # A field read with a default would turn a damaged checkpoint into a
        # different run: a deployment_attempted that reads as false skips the
        # teardown of whatever the run deployed.
        problem = _checkpoint_problem(raw)
        if problem is not None:
            raise ValueError(f"Checkpoint {path} is corrupt: {problem}; it cannot be resumed")
        return cls(
            identity=dict(raw["identity"]),
            created_at=raw["created_at"],
            updated_at=raw["updated_at"],
            completed_actions=list(raw["completed_actions"]),
            action_results={
                name: ActionResult.from_dict(value) for name, value in raw["action_results"].items()
            },
            deployment_attempted=raw["deployment_attempted"],
            destroyed=raw["destroyed"],
            baseline=None if raw["baseline"] is None else dict(raw["baseline"]),
            state=dict(raw["state"]),
            schema_version=SCHEMA_VERSION,
        )


#: Characters that change how a Markdown table cell renders: the escape
#: character, the cell separator, code spans, emphasis and strikethrough, links
#: and images, raw HTML and autolinks, and entity references.
_MARKDOWN_CELL_SPECIALS = re.compile(r"([\\|`*_~\[\]<>&])")


def _markdown_table_cell(text: str) -> str:
    """``text`` as one Markdown table cell that renders literally, on one line."""
    return _MARKDOWN_CELL_SPECIALS.sub(r"\\\1", " ".join(text.split()))


@dataclass
class ValidationReport:
    """Local JSON/Markdown evidence for one run; contains account-specific identifiers."""

    run_id: str
    identity: dict[str, Any]
    selected_actions: list[str]
    started_at: str
    ended_at: str | None = None
    status: Literal["running", "passed", "partial", "failed", "interrupted"] = "running"
    action_results: list[ActionResult] = field(default_factory=list)
    cleanup: dict[str, Any] = field(default_factory=dict)
    baseline: dict[str, Any] | None = None
    final_inventory: dict[str, Any] | None = None
    fatal_error: str | None = None
    schema_version: int = SCHEMA_VERSION
    #: Markdown heading and report-filename stem; sibling harnesses override
    #: both (e.g. "GCO Example Job Validation" / "example-job-validation").
    title: str = "GCO Live Release Validation"
    report_stem: str = "live-release-validation"

    def to_dict(self) -> dict[str, Any]:
        serialized = to_jsonable(self)
        if not isinstance(serialized, dict):
            raise TypeError("ValidationReport did not serialize to an object")
        return serialized

    def write(self, directory: Path) -> tuple[Path, Path]:
        """Write both report formats and return their paths."""
        ensure_private_directory(directory)
        json_path = directory / f"{self.report_stem}.json"
        markdown_path = directory / f"{self.report_stem}.md"
        atomic_write_json(json_path, self.to_dict())
        atomic_write_text(markdown_path, self.to_markdown())
        return json_path, markdown_path

    def to_markdown(self) -> str:
        """Render a compact human-reviewable report."""
        identity = self.identity
        selected_scope = ", ".join(f"`{name}`" for name in self.selected_actions) or "_none_"
        lines = [
            f"# {self.title}",
            "",
            f"- **Run:** `{self.run_id}`",
            f"- **Status:** **{self.status.upper()}**",
            f"- **Account:** `{identity.get('expected_account', 'unknown')}`",
            f"- **Commit:** `{identity.get('expected_sha', 'unknown')}`",
            f"- **Branch:** `{identity.get('expected_branch', 'unknown')}`",
            f"- **Profile:** `{identity.get('profile', 'unknown')}`",
            f"- **Selected action scope:** {selected_scope}",
            f"- **Started:** `{self.started_at}`",
            f"- **Ended:** `{self.ended_at or 'in progress'}`",
            "",
            "## Actions",
            "",
            "| Action | Status | Duration | Error |",
            "|---|---:|---:|---|",
        ]
        for result in self.action_results:
            error = _markdown_table_cell(result.error or "")
            lines.append(
                f"| `{result.name}` | {result.status} | {result.duration_seconds:.3f}s | {error} |"
            )
        if not self.action_results:
            lines.append("| _none_ | skipped | 0s | |")

        lines.extend(["", "## Cleanup", "", "```json"])
        lines.append(json.dumps(to_jsonable(self.cleanup), indent=2, sort_keys=True))
        lines.append("```")

        final_summary = (self.final_inventory or {}).get("summary", {})
        lines.extend(["", "## Final inventory", "", "```json"])
        lines.append(json.dumps(to_jsonable(final_summary), indent=2, sort_keys=True))
        lines.append("```")

        failures = [result for result in self.action_results if result.status == "failed"]
        if self.fatal_error or failures:
            lines.extend(["", "## Failures", ""])
            if self.fatal_error:
                lines.extend(["```text", self.fatal_error, "```", ""])
            for result in failures:
                lines.append(f"### `{result.name}`")
                lines.extend(
                    ["", "```text", result.traceback or result.error or "unknown", "```", ""]
                )

        lines.append("")
        return "\n".join(lines)


@dataclass
class RunContext:
    """Mutable dependencies and durable state shared by action handlers."""

    settings: RunSettings
    checkpoint: RunCheckpoint
    report: ValidationReport
    cdk_context: dict[str, Any]
    deployment_regions: tuple[str, ...]
    config: Any
    session: Any
    stack_manager: Any
    aws_client: Any
    job_manager: Any
    persist_callback: Callable[[RunCheckpoint], None]
    state_lock: RLock = field(default_factory=RLock, repr=False)

    def persist(self) -> None:
        with self.state_lock:
            self.persist_callback(self.checkpoint)

    def register_job(
        self,
        *,
        name: str,
        namespace: str,
        region: str,
        path: str,
        run_label: str,
        transport_region: str | None,
    ) -> dict[str, Any]:
        """Checkpoint one deterministic Job before submitting it.

        The record is not destructive authority until an exact Kubernetes UID
        has been observed together with the expected run/path labels.
        """
        with self.state_lock:
            raw_jobs = self.checkpoint.state.setdefault("jobs", [])
            if not isinstance(raw_jobs, list) or any(
                not isinstance(item, dict) for item in raw_jobs
            ):
                raise RuntimeError("Checkpoint jobs must be a list of objects")
            jobs = cast(list[dict[str, Any]], raw_jobs)
            matches = [
                item
                for item in jobs
                if item.get("name") == name
                and item.get("namespace") == namespace
                and item.get("region") == region
                and item.get("path") == path
            ]
            if len(matches) > 1:
                raise RuntimeError(
                    f"Checkpoint contains duplicate Job records for {region}:{namespace}/{name}"
                )
            expected = {
                "name": name,
                "namespace": namespace,
                "region": region,
                "path": path,
                "run_label": run_label,
                "transport_region": transport_region,
            }
            if matches:
                record = matches[0]
                for key, value in expected.items():
                    if record.get(key) != value:
                        raise RuntimeError(
                            f"Checkpoint Job identity changed for {region}:{namespace}/{name}: {key}"
                        )
                record.setdefault(
                    "submission_state",
                    "appeared" if record.get("uid") else "registered",
                )
            else:
                record = {
                    **expected,
                    "uid": None,
                    "deleted": False,
                    "submission_state": "registered",
                }
                jobs.append(record)
            self.persist_callback(self.checkpoint)
            return record

    def prepare_job_submission(
        self,
        record: dict[str, Any],
        *,
        envelope: dict[str, Any],
        resumable: bool,
    ) -> None:
        """Persist one immutable canonical envelope before any submission attempt."""
        canonical = to_jsonable(envelope)
        if not isinstance(canonical, dict):
            raise RuntimeError("A Job submission envelope must be a JSON object")
        with self.state_lock:
            state = str(record.get("submission_state") or "registered")
            previous = record.get("submission_envelope")
            if previous is not None and previous != canonical:
                raise RuntimeError("Checkpointed Job submission envelope changed")
            previous_resumable = record.get("submission_resumable")
            if previous_resumable is not None and bool(previous_resumable) != resumable:
                raise RuntimeError("Checkpointed Job resumability contract changed")
            if state == "registered":
                record["submission_state"] = "prepared"
            elif state not in {
                "prepared",
                "submitting",
                "submitted",
                "appeared",
                "deleted",
                "blocked",
                "not_submitted",
            }:
                raise RuntimeError(f"Cannot prepare Job submission from state {state!r}")
            record["submission_envelope"] = canonical
            record["submission_resumable"] = resumable
            self.persist_callback(self.checkpoint)

    def begin_job_submission(
        self,
        record: dict[str, Any],
        *,
        reconciliation_timeout_seconds: int,
    ) -> None:
        """Persist the ambiguous check/use boundary immediately before submission."""
        with self.state_lock:
            state = str(record.get("submission_state") or "registered")
            resumable = bool(record.get("submission_resumable", False))
            if state != "prepared" and not (state == "submitting" and resumable):
                raise RuntimeError(f"Cannot begin Job submission from state {state!r}")
            if not isinstance(record.get("submission_envelope"), dict):
                raise RuntimeError("Cannot submit a Job without a checkpointed envelope")
            now = time.time()
            record["submission_state"] = "submitting"
            record["submission_started_at"] = now
            record["submission_reconcile_deadline"] = now + reconciliation_timeout_seconds
            record["submission_attempts"] = int(record.get("submission_attempts") or 0) + 1
            self.persist_callback(self.checkpoint)

    def finish_job_submission(
        self,
        record: dict[str, Any],
        submission: dict[str, Any],
        *,
        appearance_timeout_seconds: int,
    ) -> None:
        """Persist an acknowledgement and begin a fresh bounded appearance window."""
        with self.state_lock:
            state = str(record.get("submission_state") or "")
            if state not in {"submitting", "submitted", "appeared"}:
                raise RuntimeError(f"Cannot finish Job submission from state {state!r}")
            acknowledged_at = time.time()
            if state != "appeared":
                record["submission_state"] = "submitted"
            record["submission"] = to_jsonable(submission)
            record["submission_acknowledged_at"] = acknowledged_at
            record["appearance_deadline"] = acknowledged_at + appearance_timeout_seconds
            self.persist_callback(self.checkpoint)

    def block_job_submission(self, record: dict[str, Any], reason: str) -> None:
        """Fail closed when a non-idempotent submission cannot be reconciled."""
        with self.state_lock:
            record["submission_state"] = "blocked"
            record["submission_blocked_reason"] = reason
            record["submission_blocked_at"] = time.time()
            self.persist_callback(self.checkpoint)

    def reject_job_submission(
        self,
        record: dict[str, Any],
        *,
        status_code: int,
        message: str,
        resources: list[dict[str, Any]],
    ) -> None:
        """Record that the API refused the submission and created nothing.

        The manifest-API counterpart of the central-queue proofs below: the
        API answered the POST, and its answer (a 4xx whose every reported
        resource is ``failed``, or that reports none) is proof no apply ran, so
        the record is ``not_submitted`` — authoritative absence — with the
        answer kept as evidence. Without it the record sat in ``submitting``
        and teardown waited out the reconciliation window, then blocked on
        "may have escaped" (the fourth #502 release attempt, whose probe Job
        was rejected at admission). A lifecycle never replays a rejected
        envelope: it is immutable and would meet the same answer.
        """
        with self.state_lock:
            state = str(record.get("submission_state") or "")
            if state != "submitting":
                raise RuntimeError(f"Cannot record a rejected Job submission from state {state!r}")
            now = time.time()
            record["submission_state"] = "not_submitted"
            record["not_submitted_at"] = now
            record["submission_rejected_at"] = now
            record["submission_rejection"] = {
                "status_code": int(status_code),
                "message": str(message),
                "resources": to_jsonable(resources),
            }
            self.persist_callback(self.checkpoint)

    def mark_job_not_submitted(self, record: dict[str, Any]) -> None:
        """Record authoritative absence only before a side effect could escape."""
        with self.state_lock:
            state = str(record.get("submission_state") or "registered")
            if state not in {"registered", "prepared", "not_submitted"}:
                raise RuntimeError(f"Cannot mark Job not submitted from state {state!r}")
            record["submission_state"] = "not_submitted"
            record["not_submitted_at"] = time.time()
            self.persist_callback(self.checkpoint)

    def mark_central_job_cancelled_before_claim(
        self,
        record: dict[str, Any],
        *,
        job_id: str,
    ) -> None:
        """Record terminal queue proof that a central Job never reached a worker."""
        if not job_id:
            raise RuntimeError("Central cancellation proof requires a queue Job ID")
        with self.state_lock:
            state = str(record.get("submission_state") or "registered")
            previous_job_id = record.get("central_cancelled_before_claim_job_id")
            if state == "not_submitted" and previous_job_id == job_id:
                return
            if state not in {"submitting", "submitted"}:
                raise RuntimeError(f"Cannot apply central cancellation proof from state {state!r}")
            if record.get("path") != "dynamodb" or record.get("uid"):
                raise RuntimeError(
                    "Central cancellation proof cannot replace immutable Kubernetes UID evidence"
                )
            record["submission_state"] = "not_submitted"
            record["central_cancelled_before_claim_job_id"] = job_id
            record["central_cancelled_before_claim_at"] = time.time()
            self.persist_callback(self.checkpoint)

    def mark_central_job_not_created_by_worker(
        self,
        record: dict[str, Any],
        *,
        job_id: str,
    ) -> None:
        """Record explicit worker proof that Kubernetes mutation never began."""
        if not job_id:
            raise RuntimeError("Central worker no-workload proof requires a queue Job ID")
        with self.state_lock:
            state = str(record.get("submission_state") or "registered")
            previous_job_id = record.get("central_worker_not_created_job_id")
            if state == "not_submitted" and previous_job_id == job_id:
                return
            if state not in {"submitting", "submitted"}:
                raise RuntimeError(
                    f"Cannot apply central worker no-workload proof from state {state!r}"
                )
            central_identity = (
                record.get("k8s_job_name"),
                record.get("k8s_job_namespace"),
                record.get("k8s_job_uid"),
            )
            if (
                record.get("path") != "dynamodb"
                or record.get("uid") is not None
                or any(value is not None for value in central_identity)
            ):
                raise RuntimeError(
                    "Central worker no-workload proof cannot replace Kubernetes identity evidence"
                )
            if record.get("central_cancelled_before_claim_job_id") is not None:
                raise RuntimeError(
                    "Central worker no-workload proof conflicts with cancellation proof"
                )
            record["submission_state"] = "not_submitted"
            record["central_worker_not_created_job_id"] = job_id
            record["central_worker_not_created_at"] = time.time()
            self.persist_callback(self.checkpoint)

    def bind_central_job_identity(
        self,
        record: dict[str, Any],
        *,
        job_id: str,
        name: str,
        namespace: str,
        uid: str,
        appearance_timeout_seconds: int,
    ) -> bool:
        """Bind a requested central-queue record to its immutable Kubernetes Job.

        The requested name and namespace remain canonical submission/replay
        identity. The worker-persisted identity is a separate destructive
        authority and starts one fresh workload-appearance window when first
        observed.
        """
        if record.get("path") != "dynamodb":
            raise RuntimeError("Central Kubernetes identity requires a DynamoDB workload record")
        if not all((job_id, name, namespace, uid)):
            raise RuntimeError("Central Kubernetes identity fields must all be non-empty")
        if appearance_timeout_seconds <= 0:
            raise RuntimeError("Central workload appearance timeout must be positive")

        immutable = {
            "central_queue_job_id": job_id,
            "k8s_job_name": name,
            "k8s_job_namespace": namespace,
            "k8s_job_uid": uid,
        }
        with self.state_lock:
            present = {key: record.get(key) for key in immutable}
            populated = [value is not None for value in present.values()]
            if any(populated):
                if not all(populated):
                    raise RuntimeError("Checkpoint contains a partial central Kubernetes identity")
                for key, value in immutable.items():
                    if present[key] != value:
                        raise RuntimeError(
                            f"Central Kubernetes identity changed for {job_id}: {key}"
                        )
                if record.get("uid") != uid:
                    raise RuntimeError(
                        "Central Kubernetes UID disagrees with checkpoint ownership authority"
                    )
                return False

            previous_uid = record.get("uid")
            if previous_uid is not None and previous_uid != uid:
                raise RuntimeError(
                    f"Kubernetes Job UID changed from {previous_uid!r} to {uid!r}; "
                    "refusing central ownership"
                )
            bound_at = time.time()
            was_deleted = bool(record.get("deleted"))
            record.update(immutable)
            record["uid"] = uid
            record["central_identity_bound_at"] = bound_at
            record["appearance_deadline"] = bound_at + appearance_timeout_seconds
            if was_deleted:
                record["requested_identity_deletion_superseded_at"] = bound_at
                record.pop("deleted_at", None)
            record["deleted"] = False
            record["submission_state"] = "appeared"
            self.persist_callback(self.checkpoint)
            return True

    def record_job_uid(self, record: dict[str, Any], uid: str) -> None:
        """Bind a pending Job record to one immutable Kubernetes UID."""
        if not uid:
            raise RuntimeError("Cannot checkpoint an empty Kubernetes Job UID")
        with self.state_lock:
            persisted_central_uid = record.get("k8s_job_uid")
            if persisted_central_uid is not None and persisted_central_uid != uid:
                raise RuntimeError(
                    "Observed Kubernetes Job UID differs from persisted central worker identity"
                )
            previous = record.get("uid")
            if previous == uid:
                return
            if previous is not None:
                raise RuntimeError(
                    f"Kubernetes Job UID changed from {previous!r} to {uid!r}; refusing ownership"
                )
            record["uid"] = uid
            record["submission_state"] = "appeared"
            self.persist_callback(self.checkpoint)

    def mark_job_deleted(self, record: dict[str, Any]) -> None:
        with self.state_lock:
            record["deleted"] = True
            record["submission_state"] = "deleted"
            record["deleted_at"] = time.time()
            self.persist_callback(self.checkpoint)
