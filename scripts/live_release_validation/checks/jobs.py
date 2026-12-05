"""Job submission, appearance, terminal-state, and deletion helpers."""

from __future__ import annotations

import copy
import hashlib
import re
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast
from urllib.parse import quote

from cli.aws_client import ManifestSubmissionError
from cli.jobs import resolve_submission_identity

from ..constants import (
    _CENTRAL_MANAGED_BY_LABEL,
    _CENTRAL_ORIGINAL_NAME_ANNOTATION,
    _CENTRAL_QUEUE_ID_ANNOTATION,
    _CENTRAL_QUEUE_KEY_LABEL,
    _PATH_JOB_LABEL,
    _RUN_JOB_LABEL,
    MANIFEST_DIR,
)
from ..context import (
    _job_transport_region,
)
from ..models import RunContext


def _run_token(run_id: str) -> str:
    token = re.sub(r"[^a-z0-9-]+", "-", run_id.lower()).strip("-")
    token = re.sub(r"-+", "-", token)[:24].rstrip("-")
    if not token:
        raise RuntimeError("run_id does not contain a Kubernetes-safe token")
    return token


def _replace_token(value: Any, token: str, extra: Mapping[str, str] | None = None) -> Any:
    """Substitute ``__RUN_TOKEN__``, then each of ``extra``'s placeholders, in every string."""
    if isinstance(value, str):
        value = value.replace("__RUN_TOKEN__", token)
        for placeholder, replacement in (extra or {}).items():
            value = value.replace(placeholder, replacement)
        return value
    if isinstance(value, list):
        return [_replace_token(item, token, extra) for item in value]
    if isinstance(value, dict):
        return {key: _replace_token(item, token, extra) for key, item in value.items()}
    return value


def _load_manifest(
    ctx: RunContext, filename: str, tokens: Mapping[str, str] | None = None
) -> tuple[list[dict[str, Any]], str, str]:
    # MANIFEST_DIR is anchored at the package root by constants.py; never
    # resolve manifests relative to this module's __file__ (that is exactly
    # what failed in run retry1-8002d6c80f62 when this helper moved here).
    path = MANIFEST_DIR / filename
    manifests = ctx.job_manager.load_manifests(str(path))
    manifests = _replace_token(manifests, _run_token(ctx.settings.run_id), tokens)
    job = next(item for item in manifests if item.get("kind") == "Job")
    name = str(job["metadata"]["name"])
    namespace = str(job["metadata"]["namespace"])
    return manifests, name, namespace


def _central_workload_identity(record: dict[str, Any]) -> tuple[str, str, str] | None:
    values = (
        record.get("k8s_job_name"),
        record.get("k8s_job_namespace"),
        record.get("k8s_job_uid"),
    )
    populated = [value is not None for value in values]
    if any(populated) and not all(populated):
        raise RuntimeError("Checkpoint contains a partial central Kubernetes identity")
    if not any(populated):
        return None
    identity = tuple(str(value or "") for value in values)
    if not all(identity):
        raise RuntimeError("Checkpoint contains an empty central Kubernetes identity field")
    return cast(tuple[str, str, str], identity)


def _effective_job_identity(record: dict[str, Any]) -> tuple[str, str]:
    if record.get("path") == "dynamodb":
        central_identity = _central_workload_identity(record)
        if central_identity is None:
            raise RuntimeError(
                "Central workload Kubernetes identity has not been bound from DynamoDB"
            )
        return central_identity[0], central_identity[1]
    return str(record["name"]), str(record["namespace"])


def _job_reference_identity(record: dict[str, Any]) -> tuple[str, str]:
    if record.get("path") == "dynamodb":
        central_identity = _central_workload_identity(record)
        if central_identity is not None:
            return central_identity[0], central_identity[1]
    return str(record["name"]), str(record["namespace"])


def _job_api_path(record: dict[str, Any], suffix: str = "") -> str:
    actual_name, actual_namespace = _effective_job_identity(record)
    namespace = quote(actual_namespace, safe="")
    name = quote(actual_name, safe="")
    return f"/api/v1/jobs/{namespace}/{name}{suffix}"


def _response_json(response: Any, operation: str) -> dict[str, Any]:
    try:
        value = response.json()
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{operation} returned invalid JSON: {response.text}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"{operation} returned a non-object JSON response")
    return value


def _verify_response_region(data: dict[str, Any], expected_region: str, operation: str) -> None:
    actual_region = str(data.get("region") or "")
    if actual_region != expected_region:
        raise RuntimeError(
            f"{operation} came from Region {actual_region or 'unknown'}, expected {expected_region}"
        )


def _validate_central_workload_metadata(
    record: dict[str, Any],
    metadata: dict[str, Any],
    labels: dict[str, Any],
    uid: str,
) -> None:
    queue_job_id = str(record.get("central_queue_job_id") or "")
    expected_uid = str(record.get("k8s_job_uid") or "")
    if not queue_job_id or not expected_uid:
        raise RuntimeError("Central workload is missing immutable queue/UID authority")
    if uid != expected_uid:
        raise RuntimeError("Kubernetes Job UID differs from persisted central worker identity")
    if labels.get(_CENTRAL_MANAGED_BY_LABEL) != "central-queue":
        raise RuntimeError("Central Job managed-by label does not match the worker contract")
    expected_queue_key = hashlib.sha256(queue_job_id.encode("utf-8")).hexdigest()[:32]
    if labels.get(_CENTRAL_QUEUE_KEY_LABEL) != expected_queue_key:
        raise RuntimeError("Central Job queue-key label does not match its queue ID")
    annotations = metadata.get("annotations")
    if not isinstance(annotations, dict):
        raise RuntimeError("Central Job lookup omitted ownership annotations")
    if annotations.get(_CENTRAL_QUEUE_ID_ANNOTATION) != queue_job_id:
        raise RuntimeError("Central Job queue ID annotation does not match the checkpoint")
    if annotations.get(_CENTRAL_ORIGINAL_NAME_ANNOTATION) != record["name"]:
        raise RuntimeError("Central Job original-name annotation does not match the request")


def _get_owned_job(ctx: RunContext, record: dict[str, Any]) -> dict[str, Any] | None:
    """Return a Job only after authoritative HTTP and UID/label verification."""
    actual_name, actual_namespace = _effective_job_identity(record)
    response = ctx.aws_client.make_authenticated_request(
        method="GET",
        path=_job_api_path(record),
        target_region=record.get("transport_region"),
    )
    if response.status_code == 404:
        return None
    if not response.ok:
        raise RuntimeError(
            f"Job lookup failed for {record['region']}:{actual_namespace}/{actual_name}: "
            f"{response.status_code} {response.text}"
        )
    data = _response_json(response, "Job lookup")
    _verify_response_region(data, str(record["region"]), "Job lookup")
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        raise RuntimeError("Job lookup omitted metadata")
    if metadata.get("name") != actual_name or metadata.get("namespace") != actual_namespace:
        raise RuntimeError("Job lookup returned a different Kubernetes identity")
    labels = metadata.get("labels")
    if not isinstance(labels, dict):
        raise RuntimeError("Job lookup omitted ownership labels")
    if labels.get(_RUN_JOB_LABEL) != record["run_label"]:
        raise RuntimeError("Job run label does not match the checkpoint")
    if labels.get(_PATH_JOB_LABEL) != record["path"]:
        raise RuntimeError("Job validation-path label does not match the checkpoint")
    uid = str(metadata.get("uid") or "")
    if not uid:
        raise RuntimeError("Job lookup omitted metadata.uid")
    if record.get("path") == "dynamodb":
        _validate_central_workload_metadata(record, metadata, labels, uid)
    ctx.record_job_uid(record, uid)
    return data


def _rejected_submission_reason(
    path: str, record: dict[str, Any], existing: dict[str, Any] | None
) -> str:
    """Why a lifecycle cannot continue past a submission the API rejected."""
    rejection = record.get("submission_rejection")
    rejection = rejection if isinstance(rejection, dict) else {}
    reason = (
        f"{path} submission was rejected by the API on a previous attempt "
        f"(HTTP {rejection.get('status_code')}): {rejection.get('message')}; "
        "the checkpointed envelope is immutable, so it is not replayed"
    )
    if existing is not None:
        reason += (
            "; a Job with the run's identity exists despite the recorded proof of "
            f"non-creation and is bound to UID {record.get('uid')!r} for cleanup"
        )
    return reason


def _reactivate_deleted_job_record(ctx: RunContext, record: dict[str, Any]) -> None:
    """Permit a crash-window replay only after authoritative prior absence."""
    if not record.get("deleted"):
        return
    if _get_owned_job(ctx, record) is not None:
        raise RuntimeError("Checkpoint marks a Job deleted but the exact UID still exists")
    with ctx.state_lock:
        previous_uid = record.get("uid")
        if previous_uid:
            record.setdefault("previous_uids", []).append(previous_uid)
        record["uid"] = None
        record["deleted"] = False
        record["submission_state"] = "registered"
        for key in (
            "submission_started_at",
            "submission_reconcile_deadline",
            "submission_acknowledged_at",
            "appearance_deadline",
            "submission",
            "submission_envelope",
            "submission_resumable",
            "submission_blocked_reason",
            "submission_blocked_at",
            "submission_rejected_at",
            "submission_rejection",
            "not_submitted_at",
            "validation_evidence",
            "deleted_at",
        ):
            record.pop(key, None)
        ctx.persist_callback(ctx.checkpoint)


def _job_appearance_timeout(ctx: RunContext) -> int:
    return min(ctx.settings.job_timeout_seconds, ctx.settings.queue_timeout_seconds)


def _wait_for_owned_job_appearance(
    ctx: RunContext,
    record: dict[str, Any],
    *,
    raise_on_timeout: bool = True,
) -> dict[str, Any] | None:
    raw_deadline = record.get("appearance_deadline")
    if raw_deadline is None:
        deadline = time.time() + _job_appearance_timeout(ctx)
        with ctx.state_lock:
            record["appearance_deadline"] = deadline
            ctx.persist_callback(ctx.checkpoint)
    else:
        deadline = float(raw_deadline)
    while True:
        job = _get_owned_job(ctx, record)
        if job is not None:
            return job
        if time.time() >= deadline:
            if raise_on_timeout:
                actual_name, actual_namespace = _effective_job_identity(record)
                raise TimeoutError(
                    f"Job {record['region']}:{actual_namespace}/{actual_name} "
                    "did not appear before the bounded submission deadline"
                )
            return None
        time.sleep(ctx.settings.poll_interval_seconds)


def _wait_for_ambiguous_job_reconciliation(
    ctx: RunContext,
    record: dict[str, Any],
) -> dict[str, Any] | None:
    """Observe a non-replayable escaped submission until its distinct deadline."""
    raw_deadline = record.get("submission_reconcile_deadline")
    if raw_deadline is None:
        raise RuntimeError("Ambiguous Job submission has no reconciliation deadline")
    deadline = float(raw_deadline)
    while True:
        job = _get_owned_job(ctx, record)
        if job is not None:
            return job
        if time.time() >= deadline:
            return None
        time.sleep(ctx.settings.poll_interval_seconds)


def _job_status(job: dict[str, Any]) -> str:
    status = job.get("status") or {}
    for condition in status.get("conditions") or []:
        if condition.get("type") == "Complete" and condition.get("status") == "True":
            return "succeeded"
        if condition.get("type") == "Failed" and condition.get("status") == "True":
            return "failed"
    return "running" if int(status.get("active") or 0) > 0 else "pending"


def _wait_for_owned_job_terminal(
    ctx: RunContext, record: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    deadline = time.monotonic() + ctx.settings.job_timeout_seconds
    history: list[dict[str, Any]] = []
    while True:
        job = _get_owned_job(ctx, record)
        if job is None:
            raise RuntimeError("An owned Job disappeared before reaching a terminal state")
        status = _job_status(job)
        history.append({"at": time.time(), "status": status})
        if status in {"succeeded", "failed"}:
            return job, history
        if time.monotonic() >= deadline:
            actual_name, actual_namespace = _effective_job_identity(record)
            raise TimeoutError(
                f"Job {record['region']}:{actual_namespace}/{actual_name} "
                f"did not complete within {ctx.settings.job_timeout_seconds}s"
            )
        time.sleep(ctx.settings.poll_interval_seconds)


def _owned_job_logs(ctx: RunContext, record: dict[str, Any], tail: int = 200) -> str:
    if _get_owned_job(ctx, record) is None:
        raise RuntimeError("Owned Job disappeared before its logs were read")
    actual_name, actual_namespace = _effective_job_identity(record)
    response = ctx.aws_client.make_authenticated_request(
        method="GET",
        path=_job_api_path(record, f"/logs?tail={tail}"),
        target_region=record.get("transport_region"),
    )
    if not response.ok:
        raise RuntimeError(f"Job log lookup failed: {response.status_code} {response.text}")
    data = _response_json(response, "Job log lookup")
    _verify_response_region(data, str(record["region"]), "Job log lookup")
    if data.get("job_name") != actual_name or data.get("namespace") != actual_namespace:
        raise RuntimeError("Job log lookup returned a different Job identity")
    return str(data.get("logs") or "")


def _api_instant(value: object) -> datetime | None:
    """``value`` as an ISO 8601 instant with a UTC offset, else ``None``.

    The API prints ``+00:00`` where kubectl prints ``Z``; both parse to the
    same instant.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _job_pod_controller_uid(pod: dict[str, Any]) -> object:
    labels = (pod.get("metadata") or {}).get("labels") or {}
    return labels.get("batch.kubernetes.io/controller-uid", labels.get("controller-uid"))


def _read_owned_job_pods(ctx: RunContext, record: dict[str, Any]) -> dict[str, Any]:
    """``GET /api/v1/jobs/{namespace}/{name}/pods`` for the record's Job, its identity checked."""
    actual_name, actual_namespace = _effective_job_identity(record)
    response = ctx.aws_client.make_authenticated_request(
        method="GET",
        path=_job_api_path(record, "/pods"),
        target_region=record.get("transport_region"),
    )
    if not response.ok:
        raise RuntimeError(f"Job pod lookup failed: {response.status_code} {response.text}")
    data = _response_json(response, "Job pod lookup")
    _verify_response_region(data, str(record["region"]), "Job pod lookup")
    if data.get("job_name") != actual_name or data.get("namespace") != actual_namespace:
        raise RuntimeError("Job pod lookup returned a different Job identity")
    return data


def _owned_job_pod_times(ctx: RunContext, record: dict[str, Any]) -> list[dict[str, Any]]:
    """Prove the pods route reports how the completed Job's containers ran.

    ``GET /api/v1/jobs/{namespace}/{name}/pods`` reports each terminated
    container's exit code, ``startedAt`` and ``finishedAt``. Every container
    of every ``Succeeded`` pod the Job's UID owns must be ``terminated`` with
    exit code 0 and two ISO 8601 instants. A pod that did not succeed (one a
    disruption replaced) is not the completion and is left out.

    The order of the two instants is not checked. The container runtime sets
    both and Kubernetes keeps them to the second, and an AWS Nitro Sandbox
    container has reported its ``finishedAt`` before its ``startedAt``. The
    route reports them as the API server holds them, which its unit tests pin.
    """
    actual_name, actual_namespace = _effective_job_identity(record)
    data = _read_owned_job_pods(ctx, record)
    owned = [
        pod
        for pod in data.get("pods") or []
        if isinstance(pod, dict) and _job_pod_controller_uid(pod) == record.get("uid")
    ]
    succeeded = [pod for pod in owned if (pod.get("status") or {}).get("phase") == "Succeeded"]
    if not succeeded:
        phases = sorted(str((pod.get("status") or {}).get("phase")) for pod in owned)
        raise RuntimeError(
            f"Job {actual_namespace}/{actual_name} completed, but the pods route lists no "
            f"Succeeded pod of it (phases: {phases})"
        )
    problems: list[str] = []
    evidence: list[dict[str, Any]] = []
    for pod in succeeded:
        pod_name = str((pod.get("metadata") or {}).get("name"))
        statuses = [
            status
            for status in (pod.get("status") or {}).get("containerStatuses") or []
            if isinstance(status, dict)
        ]
        if not statuses:
            problems.append(f"{pod_name} reports no container status")
        containers: list[dict[str, Any]] = []
        for status in statuses:
            label = f"{pod_name}/{status.get('name')}"
            exit_code = status.get("exitCode")
            started = _api_instant(status.get("startedAt"))
            finished = _api_instant(status.get("finishedAt"))
            if status.get("state") != "terminated":
                problems.append(f"{label} is {status.get('state')!r}, not terminated")
            if type(exit_code) is not int or exit_code != 0:
                problems.append(f"{label} exited {exit_code!r}, not 0")
            for field, value in (("startedAt", started), ("finishedAt", finished)):
                if value is None:
                    problems.append(
                        f"{label} {field} {status.get(field)!r} is not an ISO 8601 instant"
                    )
            containers.append(
                {
                    key: status.get(key)
                    for key in ("name", "state", "exitCode", "startedAt", "finishedAt")
                }
            )
        evidence.append({"name": pod_name, "containers": containers})
    if problems:
        raise RuntimeError(
            f"Job {actual_namespace}/{actual_name}: the pods route misreports its completed "
            "containers: " + "; ".join(problems)
        )
    return evidence


def _wait_for_owned_job_absence(ctx: RunContext, record: dict[str, Any]) -> None:
    consecutive_absent = 0
    deadline = time.monotonic() + 180
    while True:
        current = _get_owned_job(ctx, record)
        if current is None:
            consecutive_absent += 1
            if consecutive_absent >= 3:
                return
        else:
            consecutive_absent = 0
        if time.monotonic() >= deadline:
            actual_name, actual_namespace = _effective_job_identity(record)
            raise TimeoutError(
                f"Job {record['region']}:{actual_namespace}/{actual_name} remained visible"
            )
        time.sleep(min(5, ctx.settings.poll_interval_seconds))


def _delete_owned_job(ctx: RunContext, record: dict[str, Any]) -> dict[str, Any]:
    state = str(record.get("submission_state") or "registered")
    if record.get("path") == "dynamodb" and _central_workload_identity(record) is None:
        if state in {"registered", "prepared", "not_submitted"}:
            ctx.mark_job_not_submitted(record)
            ctx.mark_job_deleted(record)
            return {"not_submitted": True, "already_absent": True}
        raise RuntimeError(
            "Central Job submission may have escaped but no worker-persisted Kubernetes "
            "identity was bound; cleanup remains unresolved"
        )

    current = _get_owned_job(ctx, record)
    if current is None and state == "submitting" and not record.get("uid"):
        current = _wait_for_ambiguous_job_reconciliation(ctx, record)
    elif current is None and state == "submitted" and not record.get("uid"):
        current = _wait_for_owned_job_appearance(ctx, record, raise_on_timeout=False)
    if current is None:
        if record.get("uid"):
            _wait_for_owned_job_absence(ctx, record)
            ctx.mark_job_deleted(record)
            return {"authoritative_absence_after_uid_observation": True}
        if state in {"registered", "prepared", "not_submitted"}:
            ctx.mark_job_not_submitted(record)
            ctx.mark_job_deleted(record)
            absent: dict[str, Any] = {"not_submitted": True, "already_absent": True}
            if record.get("submission_rejection") is not None:
                # The API refused the POST with proof it created nothing
                # (RunContext.reject_job_submission); the lookup just confirmed
                # the absence, with no reconciliation wait. A Job that exists
                # anyway carries the run's labels, so the lookup above has bound
                # its UID and the deletion below runs under that authority.
                absent["submission_rejection"] = copy.deepcopy(record["submission_rejection"])
            return absent
        raise RuntimeError(
            "Job submission may have escaped but no immutable Kubernetes UID was observed; "
            "cleanup remains unresolved"
        )

    expected_uid = str(record.get("uid") or "")
    if not expected_uid:
        raise RuntimeError("Owned Job has no checkpointed UID at deletion time")
    separator = "&" if "?" in _job_api_path(record) else "?"
    response = ctx.aws_client.make_authenticated_request(
        method="DELETE",
        path=(f"{_job_api_path(record)}{separator}expected_uid={quote(expected_uid, safe='')}"),
        target_region=record.get("transport_region"),
    )
    if response.status_code == 404:
        deletion: dict[str, Any] = {"authoritative_404_after_uid_observation": True}
    elif response.status_code == 409:
        raise RuntimeError("Job UID changed before deletion; Kubernetes precondition rejected it")
    elif response.ok:
        deletion = _response_json(response, "Job deletion")
        _verify_response_region(deletion, str(record["region"]), "Job deletion")
        response_uid = deletion.get("uid")
        if response_uid is not None and str(response_uid) != expected_uid:
            raise RuntimeError("Job deletion response UID did not match the checkpoint")
    else:
        raise RuntimeError(f"Job deletion failed: {response.status_code} {response.text}")
    _wait_for_owned_job_absence(ctx, record)
    ctx.mark_job_deleted(record)
    return deletion


def _complete_job_lifecycle(
    ctx: RunContext,
    *,
    record: dict[str, Any],
    marker: str,
    delete: bool = True,
) -> dict[str, Any]:
    """Observe the Job through completion, its log marker and its pods, then delete it.

    With ``delete=False`` the Job is left for the caller, whose checks need
    it after completion; the run's teardown deletes it if the caller does not.
    """
    appeared = _wait_for_owned_job_appearance(ctx, record)
    actual_name, actual_namespace = _effective_job_identity(record)
    if appeared is None:
        raise RuntimeError(
            f"Job {actual_namespace}/{actual_name} never appeared in {record['region']}"
        )
    final, history = _wait_for_owned_job_terminal(ctx, record)
    status = _job_status(final)
    if status != "succeeded":
        raise RuntimeError(
            f"Job {actual_namespace}/{actual_name} in {record['region']} "
            f"finished with status {status}"
        )
    logs = _owned_job_logs(ctx, record)
    if marker not in logs:
        raise RuntimeError(f"Job logs did not contain expected marker {marker!r}")
    pods = _owned_job_pod_times(ctx, record)
    evidence = {
        "name": actual_name,
        "namespace": actual_namespace,
        "requested_name": record["name"],
        "requested_namespace": record["namespace"],
        "region": record["region"],
        "transport_region": record.get("transport_region"),
        "uid": record.get("uid"),
        "central_queue_job_id": record.get("central_queue_job_id"),
        "status": status,
        "status_history": history,
        "marker": marker,
        "appearance": {
            "region": appeared.get("region"),
            "uid": (appeared.get("metadata") or {}).get("uid"),
        },
        # Where the pods ran, as the API reports it (node names, instance
        # types, capacity type); the hyperpod probe requires its own.
        "scheduling": copy.deepcopy(final.get("scheduling")),
        # Each completed container's exit, as the pods route reports it.
        "pods": pods,
    }
    with ctx.state_lock:
        record["validation_evidence"] = copy.deepcopy(evidence)
        ctx.persist_callback(ctx.checkpoint)
    if not delete:
        return evidence
    deletion = _delete_owned_job(ctx, record)
    return {**evidence, "deletion": deletion}


def _register_job(
    ctx: RunContext,
    *,
    name: str,
    namespace: str,
    execution_region: str,
    path: str,
    reactivate_deleted: bool = True,
) -> dict[str, Any]:
    record = ctx.register_job(
        name=name,
        namespace=namespace,
        region=execution_region,
        path=path,
        run_label=_run_token(ctx.settings.run_id),
        transport_region=_job_transport_region(ctx, execution_region),
    )
    if reactivate_deleted:
        _reactivate_deleted_job_record(ctx, record)
    return record


def _submit_api_transport_job(
    ctx: RunContext,
    *,
    manifest_filename: str,
    path: str,
    tokens: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Submit one manifest's Job through the authenticated API; return its record and the response.

    The crash-safe submission dance shared by the ``api`` action and every
    scheduler probe: register the deterministic record, persist the envelope,
    reconcile any escaped prior submission, then submit through the manifest
    API. The response is ``None`` when an earlier attempt's Job was found
    instead. ``tokens`` substitutes further placeholders of the manifest,
    after the run token.
    """
    manifests, name, namespace = _load_manifest(ctx, manifest_filename, tokens)
    token = _run_token(ctx.settings.run_id)
    execution_region = ctx.deployment_regions[0]
    record = _register_job(
        ctx,
        name=name,
        namespace=namespace,
        execution_region=execution_region,
        path=path,
    )
    envelope = {
        "transport": "api",
        "manifests": manifests,
        "namespace": namespace,
        "execution_region": execution_region,
        "transport_region": record.get("transport_region"),
        "labels": {_RUN_JOB_LABEL: token},
    }
    ctx.prepare_job_submission(record, envelope=envelope, resumable=False)

    existing = _get_owned_job(ctx, record)
    submission: dict[str, Any] | None = None
    state = str(record.get("submission_state") or "")
    if existing is None and state == "submitting":
        existing = _wait_for_ambiguous_job_reconciliation(ctx, record)
        if existing is None:
            reason = (
                f"{path} submission crossed a non-idempotent boundary but no Job "
                "appeared; automatic replay is forbidden"
            )
            ctx.block_job_submission(record, reason)
            raise RuntimeError(reason)
    elif existing is None and state == "submitted":
        existing = _wait_for_owned_job_appearance(ctx, record)
    elif existing is None and state == "blocked":
        raise RuntimeError(
            str(record.get("submission_blocked_reason") or f"{path} submission blocked")
        )
    if record.get("submission_rejection") is not None:
        # The envelope is immutable and the deployed API has not changed, so a
        # replay would meet the same rejection; the record stays terminal and
        # teardown settles it (_delete_owned_job). A Job that exists anyway
        # contradicts the recorded proof of non-creation: the lookup has bound
        # its UID for cleanup, and the contradiction is named here.
        raise RuntimeError(_rejected_submission_reason(path, record, existing))

    if existing is None:
        if state != "prepared":
            raise RuntimeError(f"Cannot submit {path} Job from state {state!r}")
        ctx.begin_job_submission(
            record,
            reconciliation_timeout_seconds=_job_appearance_timeout(ctx),
        )
        try:
            submission = ctx.job_manager.submit_job(
                manifests,
                namespace=namespace,
                target_region=record.get("transport_region"),
                labels={_RUN_JOB_LABEL: token},
            )
        except ManifestSubmissionError as exc:
            # A rejection the API answered with proof that nothing was created
            # (every reported resource failed, or a 4xx before processing) is
            # authoritative absence, not a request that may have landed: record
            # it so teardown does not wait out the reconciliation window and
            # then block on it. Anything else stays in ``submitting`` for the
            # fail-closed reconciliation.
            if exc.nothing_created():
                ctx.reject_job_submission(
                    record,
                    status_code=exc.status_code,
                    message=str(exc),
                    resources=exc.resources,
                )
            raise
        submitted_name, submitted_namespace = resolve_submission_identity(
            submission,
            fallback_name=name,
            fallback_namespace=namespace,
        )
        if submitted_name != name or submitted_namespace != namespace:
            raise RuntimeError(
                f"{path} submission identity mismatch: "
                f"expected {namespace}/{name}, got {submitted_namespace}/{submitted_name}"
            )
        response_region = submission.get("region")
        if response_region is not None and str(response_region) != execution_region:
            raise RuntimeError(
                f"{path} submission executed in {response_region}, expected {execution_region}"
            )
        ctx.finish_job_submission(
            record,
            submission,
            appearance_timeout_seconds=_job_appearance_timeout(ctx),
        )
    return record, submission


def _run_api_transport_lifecycle(
    ctx: RunContext,
    *,
    manifest_filename: str,
    path: str,
    marker_prefix: str,
    tokens: Mapping[str, str] | None = None,
    delete: bool = True,
) -> dict[str, Any]:
    """Run one manifest's complete authenticated-API Job lifecycle.

    :func:`_submit_api_transport_job`, then observe appearance, completion,
    the log marker, and deletion. The marker is
    ``GCO_LIVE_<MARKER_PREFIX>_<run token>`` and must be emitted by the
    manifest's workload. ``delete=False`` leaves the completed Job in place
    (:func:`_complete_job_lifecycle`).
    """
    record, submission = _submit_api_transport_job(
        ctx, manifest_filename=manifest_filename, path=path, tokens=tokens
    )
    marker = f"GCO_LIVE_{marker_prefix}_{_run_token(ctx.settings.run_id)}"
    lifecycle = _complete_job_lifecycle(ctx, record=record, marker=marker, delete=delete)
    lifecycle["submission"] = submission or {"reconciled_existing_job": True}
    return lifecycle
