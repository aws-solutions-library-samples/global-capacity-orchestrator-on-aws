"""Owned, sequential managed-inference endpoint lifecycle and evidence checks."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any, cast

from scripts.example_job_validation.kube import KubectlRunner

from ..models import (
    TRITON_MODEL_VERSION,
    RunContext,
    RunSettings,
)
from .inference_commands import (
    OWNER_LABEL,
    EndpointPlan,
    _last_json_document,
    build_configure_store_command,
    build_decisions_command,
    build_delete_command,
    build_deploy_command,
    build_endpoint_plans,
    build_health_command,
    build_invoke_command,
    build_model_delete_command,
    build_model_list_command,
    build_model_upload_command,
    build_model_uri_command,
    build_models_command,
    build_structured_decision_command,
    extract_decisions,
    extract_generated_text,
    extract_structured_decision,
)
from .inference_common import (
    InferenceCommandFailure as _CommandFailure,
)
from .inference_common import (
    ManagedInferenceValidationError,
)
from .inference_inventory import KUBERNETES_INVENTORY_KINDS, InferenceInventoryMixin
from .inference_model_cache import InferenceModelCacheMixin
from .inference_runtime import InferenceRuntimeMixin
from .inference_scenarios import InferenceScenarioMixin

__all__ = [
    "KUBERNETES_INVENTORY_KINDS",
    "OWNER_LABEL",
    "EndpointPlan",
    "ManagedInferenceLifecycle",
    "ManagedInferenceValidationError",
    "build_configure_store_command",
    "build_decisions_command",
    "build_delete_command",
    "build_deploy_command",
    "build_endpoint_plans",
    "build_health_command",
    "build_invoke_command",
    "build_model_delete_command",
    "build_model_list_command",
    "build_model_upload_command",
    "build_model_uri_command",
    "build_models_command",
    "build_structured_decision_command",
    "extract_decisions",
    "extract_generated_text",
    "extract_structured_decision",
    "initialize_run_state",
]

_STATE_KEY = "inference_validation"
_MAX_PRIVATE_OUTPUT = 64 * 1024


def _step_verified(evidence: Any) -> bool:
    """Whether a leg step's checkpointed evidence says it was proven."""
    return isinstance(evidence, dict) and evidence.get("phase") == "verified"


def initialize_run_state(
    ctx: RunContext,
    settings: RunSettings,
) -> tuple[tuple[EndpointPlan, ...], dict[str, Any]]:
    """Persist a random owner nonce and immutable plan before any create check."""
    raw_state = ctx.checkpoint.state.get(_STATE_KEY)
    if raw_state is None:
        owner_nonce = secrets.token_hex(32)
        plans = build_endpoint_plans(settings, owner_nonce)
        expected_plan = [plan.private_dict(owner_nonce) for plan in plans]
        state: dict[str, Any] = {
            "contract_version": 3,
            "owner_nonce": owner_nonce,
            "phase": "planned",
            "plan": expected_plan,
            "endpoints": [
                {
                    **plan.private_dict(owner_nonce),
                    "phase": "planned",
                    "incarnation": 1,
                    "closed_incarnations": [],
                    "cleanup_phase": "not-started",
                    "validation_complete": False,
                    "absence_proven": False,
                    "owned": False,
                    "commands": [],
                    "cleanup_attempts": [],
                    "failures": [],
                }
                for plan in plans
            ],
        }
        ctx.checkpoint.state[_STATE_KEY] = state
        ctx.persist()
        return plans, state

    if not isinstance(raw_state, dict):
        raise ManagedInferenceValidationError("inference checkpoint state is invalid")
    state = cast(dict[str, Any], raw_state)
    raw_owner_nonce = state.get("owner_nonce")
    if (
        state.get("contract_version") != 3
        or not isinstance(raw_owner_nonce, str)
        or len(raw_owner_nonce) != 64
        or any(character not in "0123456789abcdef" for character in raw_owner_nonce)
    ):
        raise ManagedInferenceValidationError("inference checkpoint owner nonce is invalid")
    owner_nonce = raw_owner_nonce
    plans = build_endpoint_plans(settings, owner_nonce)
    expected_plan = [plan.private_dict(owner_nonce) for plan in plans]
    if state.get("plan") != expected_plan:
        raise ManagedInferenceValidationError("inference checkpoint plan changed")
    records = state.get("endpoints")
    if not isinstance(records, list) or len(records) != len(plans):
        raise ManagedInferenceValidationError("inference endpoint checkpoint is invalid")
    for plan, raw_record in zip(plans, records, strict=True):
        if not isinstance(raw_record, dict):
            raise ManagedInferenceValidationError("inference endpoint checkpoint is invalid")
        expected = plan.private_dict(owner_nonce)
        if any(raw_record.get(key) != value for key, value in expected.items()):
            raise ManagedInferenceValidationError("inference checkpoint endpoint identity changed")
        if (
            not isinstance(raw_record.get("incarnation"), int)
            or raw_record["incarnation"] < 1
            or not isinstance(raw_record.get("closed_incarnations"), list)
        ):
            raise ManagedInferenceValidationError("inference checkpoint incarnation state changed")
    return plans, state


class ManagedInferenceLifecycle(
    InferenceInventoryMixin, InferenceModelCacheMixin, InferenceRuntimeMixin, InferenceScenarioMixin
):
    """Run and clean the runtime matrix with durable ownership.

    Six strictly sequential scenarios: vLLM baseline, CPU-HPA and Mooncake
    store (TCP, cold tier, reconfigured mid-leg), SGLang baseline and CPU-HPA,
    and Triton baseline served from a model repository the run uploads to the
    registry and removes afterwards.
    """

    def __init__(
        self,
        *,
        ctx: RunContext,
        settings: RunSettings,
        plans: tuple[EndpointPlan, ...],
        state: dict[str, Any],
        kubectl: KubectlRunner,
        kubeconfig_path: Path,
    ) -> None:
        self.ctx = ctx
        self.settings = settings
        self.plans = plans
        self.state = state
        self.kubectl = kubectl
        self.kubeconfig_path = kubeconfig_path
        owner_nonce = state.get("owner_nonce")
        if not isinstance(owner_nonce, str) or not owner_nonce:
            raise ManagedInferenceValidationError("inference owner nonce is missing")
        self.owner_nonce = owner_nonce
        records = state.get("endpoints")
        if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
            raise ManagedInferenceValidationError("managed inference endpoint state is invalid")
        self.records = cast(list[dict[str, Any]], records)
        self._table: Any | None = None

    def _persist(self) -> None:
        self.ctx.persist()

    def _set_phase(
        self,
        record: dict[str, Any],
        phase: str,
        **values: Any,
    ) -> None:
        record["phase"] = phase
        record.update(values)
        self.state["phase"] = f"endpoint-{record['ordinal']}:{phase}"
        self._persist()

    def _record_failure(
        self,
        record: dict[str, Any],
        stage: str,
        exc: BaseException,
    ) -> None:
        failures = record.setdefault("failures", [])
        if not isinstance(failures, list):
            failures = []
            record["failures"] = failures
        failures.append({"stage": stage, "error": f"{type(exc).__name__}: {exc}"})
        record["last_failed_phase"] = stage
        self._persist()

    @property
    def table(self) -> Any:
        if self._table is None:
            try:
                resource = self.ctx.session.resource(
                    "dynamodb", region_name=self.ctx.config.global_region
                )
                self._table = resource.Table(f"{self.ctx.config.project_name}-inference-endpoints")
            except Exception as exc:
                self.state["ddb_setup_error"] = f"{type(exc).__name__}: {exc}"
                self._persist()
                raise ManagedInferenceValidationError(
                    "managed inference state store could not be opened"
                ) from None
        return self._table

    def _strong_get(self, record: dict[str, Any]) -> dict[str, Any] | None:
        try:
            response = self.table.get_item(
                Key={"endpoint_name": record["name"]},
                ConsistentRead=True,
            )
        except Exception as exc:
            self._record_failure(record, "ddb-strong-read", exc)
            raise ManagedInferenceValidationError(
                "managed inference strong state read failed; inspect the private checkpoint"
            ) from None
        item = response.get("Item") if isinstance(response, dict) else None
        if item is None:
            return None
        if not isinstance(item, dict):
            raise ManagedInferenceValidationError("managed inference state record is malformed")
        return cast(dict[str, Any], item)

    def _is_owned(self, item: dict[str, Any]) -> bool:
        labels = item.get("labels")
        return isinstance(labels, dict) and labels.get(OWNER_LABEL) == self.owner_nonce

    def _verify_item_contract(
        self,
        plan: EndpointPlan,
        item: dict[str, Any],
        record: dict[str, Any],
    ) -> None:
        lifecycle_id = item.get("lifecycle_id")
        if not isinstance(lifecycle_id, str) or not lifecycle_id:
            raise ManagedInferenceValidationError(
                "inference stored endpoint has no immutable lifecycle identity"
            )
        closed = record.get("closed_incarnations")
        closed_ids = (
            {
                entry.get("lifecycle_id")
                for entry in closed
                if isinstance(entry, dict) and isinstance(entry.get("lifecycle_id"), str)
            }
            if isinstance(closed, list)
            else set()
        )
        if lifecycle_id in closed_ids:
            raise ManagedInferenceValidationError(
                "inference endpoint reverted to a closed lifecycle incarnation"
            )
        observed_lifecycle = record.get("lifecycle_id")
        if observed_lifecycle is None:
            record["lifecycle_id"] = lifecycle_id
            self._persist()
        elif observed_lifecycle != lifecycle_id:
            raise ManagedInferenceValidationError(
                "inference endpoint incarnation changed; refusing replacement ownership"
            )
        spec = item.get("spec")
        if not isinstance(spec, dict):
            raise ManagedInferenceValidationError("managed inference stored spec is malformed")
        runtime = plan.runtime
        expected_base: dict[str, Any] = {
            "image": runtime.image,
            "port": runtime.port,
            "replicas": plan.replicas,
            "gpu_count": self.settings.gpu_count,
            "health_check_path": self.settings.runtime_health_path(runtime),
        }
        # The two launcher contracts are persisted explicitly; Triton has no
        # ``--framework`` and is recognised from its image.
        expected_base["framework"] = (
            runtime.framework if runtime.framework in ("vllm", "sglang") else None
        )
        # Every launcher receives its arguments on argv, so a stored record
        # without exactly those args is not this run's endpoint.
        expected_base["args"] = list(
            self.settings.deploy_extra_args(runtime, endpoint_name=plan.name)
        )
        # The scenario's Mooncake block (store mode with the cold tier, plus
        # the buffer size once ``configure-store`` has run) or none at all.
        expected_base["mooncake"] = self.settings.mooncake_block(
            plan.role, reconfigured=record.get("store_reconfigured") is True
        )
        for key, value in expected_base.items():
            if spec.get(key) != value:
                raise ManagedInferenceValidationError(
                    "managed inference stored endpoint contract does not match this run"
                )
        # A runtime that takes no environment persists none (``None`` or an
        # empty map); the launchers persist exactly ``MODEL``.
        expected_env = self.settings.framework_env(runtime)
        if (spec.get("env") or {}) != expected_env:
            raise ManagedInferenceValidationError(
                "managed inference stored endpoint contract does not match this run"
            )
        if runtime.uses_model_registry:
            model_source = record.get("model_source")
            if not isinstance(model_source, str) or spec.get("model_source") != model_source:
                raise ManagedInferenceValidationError(
                    "managed inference stored model source does not match this run's upload"
                )
        elif spec.get("model_source") is not None:
            raise ManagedInferenceValidationError(
                "managed inference stored endpoint unexpectedly serves from a model source"
            )
        if item.get("target_regions") != [self.settings.selected_region]:
            raise ManagedInferenceValidationError(
                "managed inference stored target region does not match this run"
            )
        if item.get("namespace") != self.settings.namespace:
            raise ManagedInferenceValidationError(
                "managed inference stored namespace does not match this run"
            )
        autoscaling = spec.get("autoscaling")
        if plan.autoscaling:
            expected_autoscaling = {
                "enabled": True,
                "min_replicas": self.settings.hpa_min_replicas,
                "max_replicas": self.settings.hpa_max_replicas,
                "metrics": [{"type": "cpu", "target": self.settings.hpa_cpu_target}],
            }
            if autoscaling != expected_autoscaling:
                raise ManagedInferenceValidationError(
                    "managed inference stored HPA contract does not match this run"
                )
        elif autoscaling is not None:
            raise ManagedInferenceValidationError(
                "managed inference baseline unexpectedly has autoscaling configured"
            )

    @staticmethod
    def _truncated(value: str) -> str:
        return value[-_MAX_PRIVATE_OUTPUT:]

    def _set_invoke_journal_outcome(
        self,
        record: dict[str, Any],
        status: str,
        **values: Any,
    ) -> None:
        """Update the durable non-replay journal in the same checkpoint write."""
        journal = record.get("invoke_journal")
        if not isinstance(journal, dict):
            raise ManagedInferenceValidationError("managed inference invoke journal is invalid")
        journal["status"] = status
        journal.update(values)

    def _run_command(
        self,
        record: dict[str, Any],
        stage: str,
        command: list[str],
        *,
        deadline: float | None = None,
    ) -> str:
        environment = dict(os.environ)
        environment["KUBECONFIG"] = str(self.kubeconfig_path)
        command_timeout = float(self.settings.command_timeout_seconds)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                commands = cast(list[dict[str, Any]], record.setdefault("commands", []))
                commands.append({"stage": stage, "argv": command, "deadline_exhausted": True})
                self._persist()
                raise _CommandFailure(f"{stage} phase deadline exhausted")
            command_timeout = min(command_timeout, remaining)
        try:
            result = subprocess.run(
                command,
                cwd=self.settings.repo_root,
                capture_output=True,
                text=True,
                timeout=command_timeout,
                env=environment,
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            commands = cast(list[dict[str, Any]], record.setdefault("commands", []))
            commands.append(
                {
                    "stage": stage,
                    "argv": command,
                    "timed_out": True,
                    "timeout_seconds": command_timeout,
                    "stdout": self._truncated(str(exc.stdout or "")),
                    "stderr": self._truncated(str(exc.stderr or "")),
                }
            )
            if stage == "invoke":
                self._set_invoke_journal_outcome(
                    record,
                    "ambiguous",
                    reason="timeout",
                    stdout=self._truncated(str(exc.stdout or "")),
                )
            self._persist()
            raise _CommandFailure(f"{stage} timed out") from None
        except (OSError, UnicodeError) as exc:
            commands = cast(list[dict[str, Any]], record.setdefault("commands", []))
            commands.append(
                {
                    "stage": stage,
                    "argv": command,
                    "launch_error": f"{type(exc).__name__}: {exc}",
                }
            )
            if stage == "invoke":
                self._set_invoke_journal_outcome(
                    record,
                    "failed",
                    reason="launch-error",
                )
            self._persist()
            raise _CommandFailure(f"{stage} could not start") from None

        commands = cast(list[dict[str, Any]], record.setdefault("commands", []))
        commands.append(
            {
                "stage": stage,
                "argv": command,
                "returncode": result.returncode,
                "stdout": self._truncated(result.stdout),
                "stderr": self._truncated(result.stderr),
            }
        )
        if stage == "invoke":
            self._set_invoke_journal_outcome(
                record,
                "succeeded" if result.returncode == 0 else "failed",
                returncode=result.returncode,
                stdout=self._truncated(result.stdout),
                stderr=self._truncated(result.stderr),
            )
        self._persist()
        if result.returncode != 0:
            raise _CommandFailure(f"{stage} exited nonzero")
        return result.stdout

    def ensure_owned_endpoint(
        self,
        plan: EndpointPlan,
        record: dict[str, Any],
    ) -> None:
        """Adopt only this run's marker, or prove collision-free absence then create."""
        item = self._strong_get(record)
        if item is not None:
            if not self._is_owned(item):
                raise ManagedInferenceValidationError(
                    "managed inference endpoint collision detected; refusing ownership"
                )
            self._verify_item_contract(plan, item, record)
            record["owned"] = True
            self._set_phase(record, "ownership-confirmed")
            return

        inventory = self.kubernetes_inventory(
            record,
            deadline=time.monotonic() + self.settings.readiness_timeout_seconds,
        )
        if any(inventory.values()):
            raise ManagedInferenceValidationError(
                "managed inference Kubernetes name collision detected; refusing creation"
            )
        self._set_phase(record, "collision-checked")
        model_source = self.ensure_model_repository(plan, record)
        self._set_phase(record, "deploy-started")
        try:
            self._run_command(
                record,
                "deploy",
                build_deploy_command(
                    self.settings, plan, self.owner_nonce, model_source=model_source
                ),
            )
        except _CommandFailure as exc:
            self._record_failure(record, "deploy", exc)
            item = self._strong_get(record)
            if item is None or not self._is_owned(item):
                raise ManagedInferenceValidationError(
                    "managed inference deploy failed; inspect the private checkpoint"
                ) from None
        self._wait_for_owned_record(plan, record)

    def _wait_for_healthy_backend(
        self,
        plan: EndpointPlan,
        record: dict[str, Any],
    ) -> dict[str, Any]:
        attempts = record.setdefault("backend_probe_attempts", [])
        if not isinstance(attempts, list):
            raise ManagedInferenceValidationError("managed backend probe history is invalid")
        deadline = time.monotonic() + self.settings.readiness_timeout_seconds
        heartbeat_at = time.monotonic()
        while True:
            if time.monotonic() >= deadline:
                raise self._timeout_error(
                    plan,
                    record,
                    "managed health did not converge before timeout",
                    reason="health-timeout",
                )
            heartbeat_at = self.keep_cluster_tunnel_alive(record, heartbeat_at, deadline=deadline)
            item = self._strong_get(record)
            if item is None or not self._is_owned(item):
                raise ManagedInferenceValidationError("managed ownership changed during health")
            self._verify_item_contract(plan, item, record)
            statuses = item.get("region_status")
            regional = (
                statuses.get(self.settings.selected_region) if isinstance(statuses, dict) else None
            )
            if (
                item.get("desired_state") != "running"
                or not isinstance(regional, dict)
                or regional.get("state") != "running"
            ):
                raise ManagedInferenceValidationError(
                    "managed endpoint stopped running during health"
                )
            attempt: dict[str, Any] = {
                "attempt": len(attempts) + 1,
                "started_at_monotonic": time.monotonic(),
                "classification": "started",
            }
            attempts.append(attempt)

            def finish(classification: str, **values: Any) -> None:
                attempt.update(  # noqa: B023 - helper is called synchronously in this iteration
                    ended_at_monotonic=time.monotonic(), classification=classification, **values
                )
                self._persist()

            self._persist()
            try:
                output = self._run_command(
                    record,
                    "health",
                    build_health_command(self.settings, plan),
                    deadline=deadline,
                )
            except _CommandFailure as exc:
                finish("command-failed", error=str(exc))
                raise
            try:
                health = _last_json_document(output)
            except ManagedInferenceValidationError as exc:
                finish("malformed-output", error=str(exc))
                raise
            status = health.get("status") if isinstance(health, dict) else None
            http_status = health.get("http_status") if isinstance(health, dict) else None
            if (
                not isinstance(status, str)
                or isinstance(http_status, bool)
                or not isinstance(http_status, int)
            ):
                finish("malformed-contract")
                raise ManagedInferenceValidationError(
                    "managed inference health probe returned a malformed contract"
                )
            attempt.update(
                {
                    "status": status,
                    "http_status": http_status,
                    "path": health.get("path"),
                    "latency_ms": health.get("latency_ms"),
                    "body_summary": self._truncated(
                        json.dumps(health.get("body"), sort_keys=True, default=str)
                    ),
                }
            )
            if status == "healthy" and 200 <= http_status < 300:
                finish("healthy")
                return cast(dict[str, Any], health)
            retryable = status == "unhealthy" and (
                http_status in {404, 429} or 500 <= http_status < 600
            )
            if not retryable:
                finish("terminal-contract")
                raise ManagedInferenceValidationError(
                    "managed inference health probe returned a terminal status or contract"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                finish("deadline-exhausted")
                raise ManagedInferenceValidationError(
                    "managed inference health endpoint did not converge before timeout"
                )
            finish("retryable-unhealthy")
            time.sleep(min(float(self.settings.poll_interval_seconds), remaining))

    def verify_backend_probes(
        self,
        plan: EndpointPlan,
        record: dict[str, Any],
    ) -> None:
        """Require converged authenticated health and exact model discovery."""
        try:
            health = self._wait_for_healthy_backend(plan, record)
            evidence: dict[str, Any] = {
                "health": {
                    "healthy": True,
                    "http_status": health["http_status"],
                    "path": self.settings.runtime_health_path(plan.runtime),
                }
            }

            runtime = plan.runtime
            model_output = self._run_command(
                record,
                "model-info",
                build_models_command(self.settings, plan),
            )
            model_info = _last_json_document(model_output)
            if runtime.framework == "vllm":
                data = model_info.get("data") if isinstance(model_info, dict) else None
                model_ids = (
                    [
                        item.get("id")
                        for item in data
                        if isinstance(item, dict) and isinstance(item.get("id"), str)
                    ]
                    if isinstance(data, list)
                    else []
                )
                if runtime.model_id not in model_ids:
                    raise ManagedInferenceValidationError(
                        "managed vLLM model inventory omitted the configured model"
                    )
                evidence["model_info"] = {
                    "path": runtime.model_info_path,
                    "configured_model_present": True,
                    "model_revision_pinned": True,
                    "model_count": len(model_ids),
                }
            elif runtime.framework == "triton":
                # ``/v2/models/stats`` is Triton's inventory: every loaded
                # model by name and version. The generated identity model must
                # be loaded at its single version.
                stats = model_info.get("model_stats") if isinstance(model_info, dict) else None
                loaded = (
                    {
                        (entry.get("name"), str(entry.get("version")))
                        for entry in stats
                        if isinstance(entry, dict)
                    }
                    if isinstance(stats, list)
                    else set()
                )
                if (runtime.model_id, TRITON_MODEL_VERSION) not in loaded:
                    raise ManagedInferenceValidationError(
                        "managed Triton model statistics omitted the generated model"
                    )
                evidence["model_info"] = {
                    "path": runtime.model_info_path,
                    "configured_model_present": True,
                    "model_version": TRITON_MODEL_VERSION,
                    "model_count": len(loaded),
                }
            else:
                # ``gco inference models --framework sglang`` projects the
                # server's resolved launcher arguments (``/server_info``), so
                # the running process itself reports which model path and
                # which revision it was started with.
                if (
                    not isinstance(model_info, dict)
                    or model_info.get("model_path") != runtime.model_id
                    or model_info.get("revision") != runtime.model_revision
                ):
                    raise ManagedInferenceValidationError(
                        "managed SGLang /server_info did not report the exact model path "
                        "and revision"
                    )
                evidence["model_info"] = {
                    "path": runtime.model_info_path,
                    "configured_model_present": True,
                    "configured_revision_present": True,
                }
        except (ManagedInferenceValidationError, _CommandFailure) as exc:
            self._record_failure(record, "backend-probes", exc)
            raise ManagedInferenceValidationError(
                "managed inference health/model probe failed its contract"
            ) from None

        record["backend_probe_evidence"] = evidence
        self._set_phase(record, "backend-probes-verified")

    def invoke(self, plan: EndpointPlan, record: dict[str, Any]) -> None:
        """Invoke once, or recover a durable successful outcome without replay."""
        command = build_invoke_command(self.settings, plan)
        journal = record.get("invoke_journal")
        if journal is None:
            journal = {
                "status": "started",
                "framework": plan.runtime.framework,
                "request_path": plan.runtime.request_path,
                "argv": command,
            }
            record["invoke_journal"] = journal
            self._persist()
            output: str | None = None
        elif not isinstance(journal, dict):
            raise ManagedInferenceValidationError("managed inference invoke journal is invalid")
        else:
            if (
                journal.get("framework") != plan.runtime.framework
                or journal.get("request_path") != plan.runtime.request_path
                or journal.get("argv") != command
            ):
                raise ManagedInferenceValidationError(
                    "managed inference invoke journal identity changed"
                )
            status = journal.get("status")
            if status == "succeeded" and isinstance(journal.get("stdout"), str):
                output = journal["stdout"]
            elif status in {"started", "ambiguous", "failed"}:
                raise ManagedInferenceValidationError(
                    "managed inference invocation has a non-replayable persisted outcome"
                )
            else:
                raise ManagedInferenceValidationError(
                    "managed inference invoke journal status is invalid"
                )
        try:
            if output is None:
                output = self._run_command(record, "invoke", command)
            generated_text = extract_generated_text(output, plan.runtime.framework)
        except (ManagedInferenceValidationError, _CommandFailure) as exc:
            self._record_failure(record, "invoke", exc)
            raise ManagedInferenceValidationError(
                "managed inference invocation failed its response contract"
            ) from None
        record["invoke_evidence"] = {
            "framework": plan.runtime.framework,
            "generated_text_non_empty": True,
            "generated_text_length": len(generated_text),
            "replayed": False,
        }
        self._set_phase(record, "invoked")

    def _prepare_incarnation_for_resume(
        self,
        plan: EndpointPlan,
        record: dict[str, Any],
    ) -> None:
        """Rotate a fully cleaned pre-invocation lifecycle before redeploying."""
        lifecycle_id = record.get("lifecycle_id")
        if (
            record.get("cleanup_phase") != "absent"
            or not isinstance(lifecycle_id, str)
            or not lifecycle_id
            or isinstance(record.get("invoke_evidence"), dict)
            or isinstance(record.get("invoke_journal"), dict)
        ):
            return
        # Re-prove strong DDB and Kubernetes absence before closing the old incarnation.
        evidence = self.prove_absence(record)
        if evidence.get("stable_absence_observations") != 2:
            raise ManagedInferenceValidationError(
                "cleaned inference incarnation did not retain stable absence"
            )
        closed = record.setdefault("closed_incarnations", [])
        if not isinstance(closed, list):
            raise ManagedInferenceValidationError("inference closed-incarnation state is invalid")
        closed.append(
            {
                "number": record.get("incarnation", 1),
                "lifecycle_id": lifecycle_id,
                "invoked": False,
                "cleanup_phase": "absent",
                "absence_evidence": evidence,
                "commands": record.get("commands", []),
                "backend_probe_attempts": record.get("backend_probe_attempts", []),
                "tunnel_heartbeats": record.get("tunnel_heartbeats", []),
                "cleanup_attempts": record.get("cleanup_attempts", []),
                "failures": record.get("failures", []),
            }
        )
        record.update(
            {
                "incarnation": int(record.get("incarnation", 1)) + 1,
                "lifecycle_id": None,
                "owned": False,
                "phase": "planned-resume-incarnation",
                "cleanup_phase": "not-started",
                "validation_complete": False,
                "validation_steps_complete": False,
                "absence_proven": True,
                "commands": [],
                "cleanup_attempts": [],
                "failures": [],
            }
        )
        for key in (
            "backend_probe_evidence",
            "backend_probe_attempts",
            "tunnel_heartbeats",
            "invoke_evidence",
            "invoke_journal",
            "structured_decision",
            "decisions",
            "hpa_stability_observations",
            "last_hpa_replica_observation",
            "last_readiness",
            "last_failed_phase",
            "model_cache",
        ):
            record.pop(key, None)
        self.state["phase"] = f"endpoint-{plan.ordinal}:incarnation-rotated"
        self._persist()

    def run_endpoint(self, plan: EndpointPlan, record: dict[str, Any]) -> bool:
        """Run one endpoint's validation phases, or safely continue a durable resume."""
        if record.get("validation_complete") is True:
            self.prove_absence(record)
            return False
        if record.get("validation_steps_complete") is True:
            # A crash after the last step or during cleanup must never recreate
            # or reinvoke; the caller's finally only needs to finish/prove cleanup.
            record["phase"] = "validation-complete-resume"
            self._persist()
            return False
        if record.get("invoke_journal") is not None or isinstance(
            record.get("invoke_evidence"), dict
        ):
            # Invocation intent is one-way: an invoked leg is never recreated or
            # reinvoked, and it still owes the steps after its invocation.
            self._resume_after_invoke(plan, record)
            return False
        self._prepare_incarnation_for_resume(plan, record)
        record["absence_proven"] = False
        self._set_phase(record, "starting")
        self.ensure_owned_endpoint(plan, record)
        self.wait_for_ddb_running(plan, record)
        self.wait_for_kubernetes_ready(plan, record)
        if plan.autoscaling:
            self.verify_hpa_stability(plan, record)
        self.verify_backend_probes(plan, record)
        self.invoke(plan, record)
        self._verify_after_invoke(plan, record)
        return True

    def _verify_after_invoke(self, plan: EndpointPlan, record: dict[str, Any]) -> None:
        """The leg's steps after its invocation; a resume skips the ones already proven."""
        # The vLLM baseline then asks /v1/systemone through the same path,
        # and the same questions through /v1/decisions.
        if not _step_verified(record.get("structured_decision")):
            self.verify_structured_decision(plan, record)
        if not _step_verified(record.get("decisions")):
            self.verify_decisions(plan, record)
        # The store scenario then changes its configuration and must roll
        # onto it; the rolled pods are what the restart audit below sees.
        if not _step_verified(record.get("store_reconfigure")):
            self.verify_store_reconfigure(plan, record)
        # A leg served from S3 must have its model cache on EFS (skipped once proven).
        self.verify_model_cache_present(plan, record)
        # Last, so it covers the whole leg: a container that crashed or was
        # killed by a probe anywhere between creation and invocation fails
        # the leg even though every wait above was satisfied in between.
        self.verify_no_container_restarts(plan, record)
        record["validation_steps_complete"] = True
        self._persist()

    def _resume_after_invoke(self, plan: EndpointPlan, record: dict[str, Any]) -> None:
        """Finish a resumed invoked leg on the endpoint that served it, or fail it closed.

        The two decision requests, the store reconfiguration and the restart
        audit are part of the leg's contract, so a resume must still run the
        ones not yet proven. It can only while the endpoint that served the
        invocation stands: not after cleanup started, not after a step after
        the invocation failed, and not once the store reconfiguration (the
        one mutating step) stopped part-way, since its rollout proof needs
        the digest from before the change.
        """
        if record.get("failed_after_invoke") is True:
            raise ManagedInferenceValidationError(
                "managed inference leg failed a step after its invocation; a resumed run "
                "cannot validate it"
            )
        if not isinstance(record.get("invoke_evidence"), dict):
            # Recover a durable success without a request; any other persisted
            # outcome fails closed for cleanup.
            self.invoke(plan, record)
        if record.get("cleanup_phase") != "not-started":
            raise ManagedInferenceValidationError(
                "managed inference leg was cleaned up before the steps after its invocation "
                "finished; a resumed run cannot validate it"
            )
        reconfigure = record.get("store_reconfigure")
        if reconfigure is not None and not _step_verified(reconfigure):
            raise ManagedInferenceValidationError(
                "managed store reconfiguration stopped part-way; a resumed run cannot validate it"
            )
        item = self._strong_get(record)
        if item is None or not self._is_owned(item):
            raise ManagedInferenceValidationError(
                "managed inference endpoint that served the invocation is gone; a resumed "
                "run cannot validate it"
            )
        self._verify_item_contract(plan, item, record)
        self.wait_for_ddb_running(plan, record)
        self.wait_for_kubernetes_ready(plan, record)
        self._verify_after_invoke(plan, record)

    def cleanup_endpoint(self, plan: EndpointPlan, record: dict[str, Any]) -> dict[str, Any]:
        """Delete only a matching marker, then prove strong DDB and full K8s absence."""
        attempts = record.setdefault("cleanup_attempts", [])
        if not isinstance(attempts, list):
            attempts = []
            record["cleanup_attempts"] = attempts
        attempt: dict[str, Any] = {"started_at_monotonic": time.monotonic()}
        attempts.append(attempt)
        record["cleanup_phase"] = "checking-ownership"
        self._persist()

        delete_error: Exception | None = None
        item = self._strong_get(record)
        if item is not None:
            if not self._is_owned(item):
                attempt["refused_collision"] = True
                self._persist()
                raise ManagedInferenceValidationError(
                    "managed inference cleanup refused a colliding endpoint"
                )
            self._verify_item_contract(plan, item, record)
            record["owned"] = True
            if item.get("desired_state") != "deleted":
                record["cleanup_phase"] = "delete-requested"
                self._persist()
                lifecycle_id = record.get("lifecycle_id")
                if not isinstance(lifecycle_id, str) or not lifecycle_id:
                    raise ManagedInferenceValidationError(
                        "inference cleanup has no checkpointed lifecycle identity"
                    )
                try:
                    self._run_command(
                        record,
                        "delete",
                        build_delete_command(
                            self.settings,
                            plan,
                            self.owner_nonce,
                            lifecycle_id,
                        ),
                    )
                except _CommandFailure as exc:
                    delete_error = exc
                    self._record_failure(record, "delete", exc)
                    replacement = self._strong_get(record)
                    if replacement is not None and (
                        not self._is_owned(replacement)
                        or replacement.get("lifecycle_id") != record.get("lifecycle_id")
                    ):
                        attempt["refused_replacement_race"] = True
                        self._persist()
                        raise ManagedInferenceValidationError(
                            "managed inference cleanup refused a replacement endpoint"
                        ) from None

        try:
            self.clear_model_cache_probe(record)
            evidence = self.prove_absence(record)
            repository = self.cleanup_model_repository(plan, record)
            self.verify_model_cache_removed(plan, record)
        except (Exception, KeyboardInterrupt) as exc:
            attempt["completed"] = False
            attempt["error"] = f"{type(exc).__name__}: {exc}"
            if delete_error is not None:
                attempt["delete_error"] = f"{type(delete_error).__name__}: {delete_error}"
            self._persist()
            raise
        if repository is not None:
            evidence = {**evidence, "model_repository": repository.get("cleanup")}
        attempt["completed"] = True
        attempt["delete_recovered"] = delete_error is not None
        record["cleanup_phase"] = "absent"
        self._persist()
        return evidence

    def execute(self) -> dict[str, Any]:
        """Run strictly sequential endpoints and aggregate only after all cleanup attempts."""
        primary_error: Exception | KeyboardInterrupt | None = None
        cleanup_errors: list[tuple[int, Exception | KeyboardInterrupt]] = []
        validated = 0
        self.state["phase"] = "running"
        self._persist()

        try:
            for plan, record in zip(self.plans, self.records, strict=True):
                endpoint_error: Exception | KeyboardInterrupt | None = None
                ran = False
                try:
                    ran = self.run_endpoint(plan, record)
                except (Exception, KeyboardInterrupt) as exc:
                    endpoint_error = exc
                    if isinstance(record.get("invoke_evidence"), dict):
                        # Invocation is one-way, so this leg can never pass now.
                        record["failed_after_invoke"] = True
                    self._record_failure(record, str(record.get("phase", "endpoint")), exc)
                finally:
                    try:
                        self.cleanup_endpoint(plan, record)
                    except (Exception, KeyboardInterrupt) as exc:
                        cleanup_errors.append((plan.ordinal, exc))
                        self._record_failure(record, "endpoint-finally-cleanup", exc)
                        if endpoint_error is None:
                            endpoint_error = ManagedInferenceValidationError(
                                "managed inference endpoint cleanup failed"
                            )
                if endpoint_error is not None:
                    primary_error = endpoint_error
                    break
                record["validation_complete"] = True
                record["phase"] = "complete"
                record["absence_proven"] = True
                self._persist()
                validated += 1 if ran else 0
        finally:
            self.state["phase"] = "final-cleanup"
            self._persist()
            for plan, record in zip(self.plans, self.records, strict=True):
                try:
                    self.cleanup_endpoint(plan, record)
                except (Exception, KeyboardInterrupt) as exc:
                    cleanup_errors.append((plan.ordinal, exc))
                    self._record_failure(record, "aggregate-finally-cleanup", exc)

        if primary_error is not None or cleanup_errors:
            self.state["phase"] = "failed"
            self.state["cleanup_failure_count"] = len(cleanup_errors)
            self._persist()
            if primary_error is not None and not isinstance(primary_error, Exception):
                raise primary_error
            raise ManagedInferenceValidationError(
                "managed inference validation failed after all cleanup attempts; "
                f"cleanup failures: {len(cleanup_errors)}; inspect the private checkpoint"
            ) from None

        completed = sum(1 for record in self.records if record.get("validation_complete") is True)
        frameworks: dict[str, dict[str, Any]] = {}
        model_registry = {"uploaded": 0, "removed": 0}
        mooncake_store = {"cold_tier_verified": 0, "reconfigure_rolled": 0}
        structured_decisions = {"required": 0, "verified": 0}
        decisions = {"required": 0, "verified": 0}
        for plan, record in zip(self.plans, self.records, strict=True):
            framework = frameworks.setdefault(
                plan.runtime.framework,
                {**dict.fromkeys(plan.runtime.roles, False), "invocations": 0, "model_info": 0},
            )
            framework[plan.role] = record.get("validation_complete") is True
            if isinstance(record.get("invoke_evidence"), dict):
                framework["invocations"] += 1
            probes = record.get("backend_probe_evidence")
            if isinstance(probes, dict) and isinstance(probes.get("model_info"), dict):
                framework["model_info"] += 1
            repository = record.get("model_repository")
            if isinstance(repository, dict):
                model_registry["uploaded"] += repository.get("phase") == "uploaded"
                model_registry["removed"] += repository.get("cleanup") == "absent"
            if plan.structured_decision:
                structured_decisions["required"] += 1
                decision = record.get("structured_decision")
                structured_decisions["verified"] += (
                    isinstance(decision, dict) and decision.get("phase") == "verified"
                )
                decisions["required"] += 1
                decisions["verified"] += _step_verified(record.get("decisions"))
            if plan.mooncake_store:
                mooncake_store["cold_tier_verified"] += record.get("cold_tier_verified") is True
                reconfigure = record.get("store_reconfigure")
                mooncake_store["reconfigure_rolled"] += (
                    isinstance(reconfigure, dict) and reconfigure.get("phase") == "verified"
                )
        shared_proxy = self.state.get("shared_proxy_autoscaling")
        summary = {
            "endpoint_count": len(self.plans),
            "validated_or_resumed": completed,
            "newly_validated": validated,
            "execution": "strictly-sequential",
            "frameworks": frameworks,
            "model_registry": model_registry,
            "model_cache": self.model_cache_summary(),
            "mooncake_store": mooncake_store,
            "structured_decisions": structured_decisions,
            "decisions": decisions,
            "shared_proxy_autoscaling_verified": (
                isinstance(shared_proxy, dict) and shared_proxy.get("phase") == "verified"
            ),
            "all_endpoints_absent": all(
                record.get("absence_proven") is True for record in self.records
            ),
            "invocations": {
                "required_non_empty_generated_text": True,
                "completed": sum(
                    1 for record in self.records if isinstance(record.get("invoke_evidence"), dict)
                ),
            },
            "restart_audits": {
                "required": len(self.plans),
                "clean": sum(
                    1
                    for record in self.records
                    if isinstance(record.get("restart_audit"), dict)
                    and record["restart_audit"].get("restarted") == []
                ),
            },
            "hpa": {
                "target_kind": "Deployment",
                "min_replicas": self.settings.hpa_min_replicas,
                "max_replicas": self.settings.hpa_max_replicas,
                "stable_monitor_intervals": self.settings.hpa_stability_intervals,
            },
        }
        # Every step raises on its own failure, so a counter short of the
        # matrix means a step never ran: a resume that skipped it, or a
        # checkpoint that lost its evidence. Either way the matrix is unproven.
        shortfalls = self._contract_shortfalls(summary)
        if shortfalls:
            self.state["phase"] = "failed"
            self.state["contract_shortfalls"] = shortfalls
            self._persist()
            raise ManagedInferenceValidationError(
                "managed inference validation did not prove its whole contract: "
                + "; ".join(shortfalls)
            )
        self.state["phase"] = "complete"
        self._persist()
        return summary

    def _contract_shortfalls(self, summary: dict[str, Any]) -> list[str]:
        """Each counter in ``summary`` that does not cover the whole matrix."""
        shortfalls: list[str] = []

        def require(label: str, observed: Any, expected: Any) -> None:
            if observed != expected:
                shortfalls.append(f"{label}: {observed} of {expected}")

        endpoints = len(self.plans)
        require("validated endpoints", summary["validated_or_resumed"], endpoints)
        require("invocations", summary["invocations"]["completed"], endpoints)
        require("clean restart audits", summary["restart_audits"]["clean"], endpoints)
        for framework, counts in summary["frameworks"].items():
            plans = [plan for plan in self.plans if plan.runtime.framework == framework]
            unvalidated = [plan.role for plan in plans if counts[plan.role] is not True]
            if unvalidated:
                shortfalls.append(f"{framework} roles not validated: {', '.join(unvalidated)}")
            require(f"{framework} invocations", counts["invocations"], len(plans))
            require(f"{framework} model-info probes", counts["model_info"], len(plans))
        registry = sum(1 for plan in self.plans if plan.runtime.uses_model_registry)
        require("model registry uploads", summary["model_registry"]["uploaded"], registry)
        require("model registry removals", summary["model_registry"]["removed"], registry)
        require("model cache presence checks", summary["model_cache"]["present"], registry)
        require("model cache removals", summary["model_cache"]["removed"], registry)
        stores = sum(1 for plan in self.plans if plan.mooncake_store)
        store = summary["mooncake_store"]
        require("store cold tiers", store["cold_tier_verified"], stores)
        require("store reconfigurations", store["reconfigure_rolled"], stores)
        structured = summary["structured_decisions"]
        require("structured decisions", structured["verified"], structured["required"])
        decisions = summary["decisions"]
        require("decisions", decisions["verified"], decisions["required"])
        if summary["shared_proxy_autoscaling_verified"] is not True:
            shortfalls.append("shared inference-proxy autoscaling was not verified")
        if summary["all_endpoints_absent"] is not True:
            shortfalls.append("not every endpoint was proven absent")
        return shortfalls
