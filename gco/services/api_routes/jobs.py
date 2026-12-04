"""Job listing, details, logs, events, metrics, delete, and retry endpoints.

The Kubernetes client is synchronous, so every route runs its client calls in a
worker thread (``asyncio.to_thread``): one slow API-server answer then holds up
only its own request, not every request on the event loop.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from kubernetes import client as kubernetes_client

from gco.job_admission import parse_cpu_millicores, parse_memory_bytes
from gco.k8s_api_versions import METRICS_API_GROUP, METRICS_API_VERSION
from gco.k8s_objects import json_object, present
from gco.keep_warm import IDLE_ANNOTATION, IDLE_OPEN_LABEL
from gco.models import ManifestSubmissionRequest
from gco.pod_terminations import POD_TERMINATIONS_ANNOTATION, pod_terminations_summary
from gco.services.api_shared import (
    BulkDeleteRequest,
    _check_namespace,
    _check_processor,
    _collect_job_events,
    _collect_pod_scheduling,
    _empty_scheduling_info,
    _parse_job_to_dict,
    _parse_pod_to_dict,
    internal_server_error,
)
from gco.services.structured_logging import sanitize_log_value

router = APIRouter(prefix="/api/v1/jobs", tags=["Jobs"])
logger = logging.getLogger(__name__)

_LABEL_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[-_.A-Za-z0-9]{0,61}[A-Za-z0-9])?$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")


def _decode_pod_log_response(response: Any) -> str:
    """Decode the raw Kubernetes log body without converting bytes to their repr."""
    release_conn = getattr(response, "release_conn", None)
    try:
        payload = response.data if hasattr(response, "data") else response
        if isinstance(payload, str):
            return payload
        if isinstance(payload, (bytes, bytearray)):
            return bytes(payload).decode("utf-8", errors="replace")
        raise TypeError(f"Kubernetes returned an unsupported pod log payload: {type(payload)!r}")
    finally:
        if callable(release_conn):
            release_conn()


#: Longest a job-logs request waits for the pod's log. The API server fetches
#: it from the node's kubelet, and API Gateway ends a request after 29 seconds,
#: so a kubelet that cannot answer would otherwise turn the request into API
#: Gateway's bare "Endpoint request timed out". The limit is a deadline for the
#: whole read, because urllib3 retries a GET whose read times out and the
#: attempts of a per-request timeout add up past API Gateway's limit.
POD_LOG_READ_TIMEOUT_SECONDS = 20

#: Words in the 404 a job-logs request returns when the pod's node can no longer
#: serve its log. ``cli.jobs.JobManager.get_job_logs`` falls back to CloudWatch
#: Logs on them.
NODE_CANNOT_SERVE_LOGS = "no longer on its node"

#: Words in the 404 a job-logs request returns when the pod's log has not
#: arrived within POD_LOG_READ_TIMEOUT_SECONDS; the CLI falls back to
#: CloudWatch Logs on them too. It is a 404 rather than a 504 because the
#: proxy Lambdas and the CLI replay a 504 to a GET, and each replay would wait
#: on the same unanswering kubelet again.
POD_LOG_READ_TIMED_OUT = "could not read the pod's log from its node"


def _read_pod_log(processor: Any, log_kwargs: dict[str, Any]) -> str:
    """Read one pod's log and decode it; both steps wait on the API server.

    Each attempt is bounded as well as the caller's deadline, so a read the
    caller has stopped waiting for still ends within urllib3's retries.
    """
    return _decode_pod_log_response(
        processor.core_v1.read_namespaced_pod_log(
            **log_kwargs,
            _preload_content=False,
            _request_timeout=POD_LOG_READ_TIMEOUT_SECONDS,
        )
    )


def _node_cannot_serve_logs(processor: Any, node_name: str) -> str | None:
    """Why ``node_name`` cannot serve a pod's log through its kubelet, or None.

    EKS Auto Mode removes an empty node shortly after its last pod finishes:
    the instance terminates while the Node object waits on its finalizer, and
    the finished pod stays bound to it. Reading the log then waits on a kubelet
    that no longer answers. A Node being deleted, gone, or not Ready is
    reported instead; a Node that cannot be read is left to the log read.
    """
    from kubernetes.client.exceptions import ApiException as K8sApiException

    try:
        node = processor.core_v1.read_node(name=node_name)
    except K8sApiException as error:
        return "has been removed" if error.status == 404 else None
    except Exception:
        return None
    if isinstance(getattr(node.metadata, "deletion_timestamp", None), datetime):
        return "is being removed"
    conditions = getattr(node.status, "conditions", None)
    for condition in conditions if isinstance(conditions, list) else []:
        if condition.type == "Ready" and condition.status != "True":
            return "is not ready"
    return None


def _parse_exact_label_selector(selector: str | None) -> list[tuple[str, str]]:
    """Parse the API's deliberately narrow, fail-closed selector subset."""
    if selector is None:
        return []

    requirements: list[tuple[str, str]] = []
    for raw_clause in selector.split(","):
        clause = raw_clause.strip()
        if not clause or clause.count("=") != 1:
            raise ValueError(
                "Label selectors must be comma-separated exact matches in key=value form"
            )

        key, value = (part.strip() for part in clause.split("=", 1))
        if "/" in key:
            if key.count("/") != 1:
                raise ValueError(f"Invalid label key in selector: {key!r}")
            prefix, name = key.split("/", 1)
            valid_prefix = len(prefix) <= 253 and all(
                _DNS_LABEL_RE.fullmatch(part) for part in prefix.split(".")
            )
        else:
            name = key
            valid_prefix = True

        if not valid_prefix or not _LABEL_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid label key in selector: {key!r}")
        if value and not _LABEL_NAME_RE.fullmatch(value):
            raise ValueError(f"Invalid label value in selector for {key!r}")
        requirements.append((key, value))

    return requirements


def _labels_match(labels: Any, requirements: list[tuple[str, str]]) -> bool:
    """Return whether all parsed exact-match requirements are satisfied."""
    if not isinstance(labels, dict):
        return False
    return all(labels.get(key) == value for key, value in requirements)


# Labels the API server stamps on a Job's pod template (and on the Job itself
# when it was created without labels of its own). They carry the original
# Job's UID and name, so a copy that keeps them fails the generated-selector
# validation of the new Job.
_JOB_CONTROLLER_LABELS = frozenset(
    {
        "controller-uid",
        "job-name",
        "batch.kubernetes.io/controller-uid",
        "batch.kubernetes.io/job-name",
    }
)
# Annotations that describe the original object rather than the workload: how
# it was last applied, and the records the health monitor keeps on it (the
# idle time of the keep-warm nodes its pods left, how its pods ended). A retry
# starts with no record of its own.
_NON_PORTABLE_JOB_ANNOTATIONS = frozenset(
    {
        "kubectl.kubernetes.io/last-applied-configuration",
        IDLE_ANNOTATION,
        POD_TERMINATIONS_ANNOTATION,
    }
)
# Labels that describe the original object's records: an open keep-warm idle
# interval, which the health monitor would otherwise close on the retry too.
_NON_PORTABLE_JOB_LABELS = frozenset({IDLE_OPEN_LABEL})
_RETRY_NAME_SUFFIX_FORMAT = "-retry-%Y%m%d%H%M%S"
# The Job controller copies the Job name into its pods' job-name label, so the
# API server rejects Job names longer than a label value.
_MAX_JOB_NAME_LENGTH = 63


def _retry_job_name(name: str, now: datetime) -> str:
    """Name a retry, shortening the original name so the result fits a Job."""
    suffix = now.strftime(_RETRY_NAME_SUFFIX_FORMAT)
    prefix = name[: _MAX_JOB_NAME_LENGTH - len(suffix)].rstrip("-.")
    return f"{prefix}{suffix}"


def _read_job_object(processor: Any, name: str, namespace: str) -> dict[str, Any]:
    """Read a Job exactly as the API server returns it.

    The typed ``V1Job`` model is the wrong source for a copy: its
    ``to_dict()`` spells fields the Python way (``restart_policy``), which the
    API server does not recognise, and it drops any field newer than the
    client's models.
    """
    response = processor.batch_v1.read_namespaced_job(
        name=name, namespace=namespace, _preload_content=False
    )
    release_conn = getattr(response, "release_conn", None)
    try:
        job = json.loads(response.data)
    finally:
        if callable(release_conn):
            release_conn()
    if not isinstance(job, dict):
        raise TypeError(f"Kubernetes returned an unsupported Job payload: {type(job)!r}")
    return job


def _retry_job_manifest(
    original: dict[str, Any], *, original_name: str, new_name: str, namespace: str
) -> dict[str, Any]:
    """Build a new Job from the original Job object.

    The user's spec, labels and annotations carry over unchanged. What the API
    server generated for the original does not: its identity and status, the
    suspend flag, and, unless the Job manages its own selector
    (``manualSelector: true``), the generated selector and the
    controller-uid/job-name labels that tie pods to the original Job. Nor do
    the records the health monitor keeps on the original about its pods: the
    keep-warm idle intervals they left and how they ended.
    """
    metadata = original.get("metadata") or {}
    spec = copy.deepcopy(original.get("spec") or {})
    generated_selector = spec.get("manualSelector") is not True

    spec.pop("suspend", None)
    if generated_selector:
        spec.pop("selector", None)
    template = spec.get("template")
    template_metadata = template.get("metadata") if isinstance(template, dict) else None
    if isinstance(template_metadata, dict):
        template_metadata.pop("creationTimestamp", None)
        template_labels = template_metadata.get("labels")
        if generated_selector and isinstance(template_labels, dict):
            template_metadata["labels"] = {
                key: value
                for key, value in template_labels.items()
                if key not in _JOB_CONTROLLER_LABELS
            }

    labels = {
        key: value
        for key, value in (metadata.get("labels") or {}).items()
        if not (generated_selector and key in _JOB_CONTROLLER_LABELS)
        and key not in _NON_PORTABLE_JOB_LABELS
    }
    labels["gco.io/retry-of"] = original_name
    annotations = {
        key: value
        for key, value in (metadata.get("annotations") or {}).items()
        if key not in _NON_PORTABLE_JOB_ANNOTATIONS
    }
    annotations["gco.io/original-job"] = original_name

    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": new_name,
            "namespace": namespace,
            "labels": labels,
            "annotations": annotations,
        },
        "spec": spec,
    }


@router.get("")
async def list_jobs(
    namespace: str | None = Query(None, description="Filter by namespace"),
    status: str | None = Query(None, description="Filter by status"),
    limit: int = Query(50, ge=1, le=1000, description="Maximum number of jobs to return"),
    offset: int = Query(0, ge=0, description="Number of jobs to skip"),
    sort: str = Query("createdAt:desc", description="Sort field and order (field:asc|desc)"),
    label_selector: str | None = Query(
        None,
        max_length=1024,
        description="Comma-separated exact-match label filters (key=value only)",
    ),
) -> Response:
    """List Kubernetes Jobs with pagination and filtering."""
    processor = _check_processor()

    try:
        selector_requirements = _parse_exact_label_selector(label_selector)
        all_jobs = await processor.list_jobs(namespace=namespace, status_filter=status)

        if selector_requirements:
            all_jobs = [
                job
                for job in all_jobs
                if _labels_match(job.get("metadata", {}).get("labels", {}), selector_requirements)
            ]

        sort_field, sort_order = "createdAt", "desc"
        if ":" in sort:
            sort_field, sort_order = sort.split(":", 1)

        def get_sort_key(job: dict[str, Any]) -> Any:
            if sort_field == "createdAt":
                return job.get("metadata", {}).get("creationTimestamp", "")
            if sort_field == "name":
                return job.get("metadata", {}).get("name", "")
            if sort_field == "status":
                return job.get("status", {}).get("active", 0)
            return ""

        all_jobs.sort(key=get_sort_key, reverse=(sort_order == "desc"))

        total = len(all_jobs)
        paginated_jobs = all_jobs[offset : offset + limit]

        response = {
            "cluster_id": processor.cluster_id,
            "region": processor.region,
            "timestamp": datetime.now(UTC).isoformat(),
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + limit) < total,
            "count": len(paginated_jobs),
            "jobs": paginated_jobs,
        }

        return JSONResponse(status_code=200, content=response)

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise internal_server_error("listing jobs", e) from e


def _job_scheduling(processor: Any, namespace: str, name: str) -> dict[str, Any]:
    """Report the nodes a Job's pods landed on, and each node's hardware.

    Placement is supplementary to the Job read: a failure here (pods already
    garbage-collected, Node read refused) must never turn a successful job
    lookup into an error, so the failure is recorded in the payload instead.
    """
    try:
        pods = processor.core_v1.list_namespaced_pod(
            namespace=namespace, label_selector=f"job-name={name}"
        )
        return _collect_pod_scheduling(processor.core_v1, pods.items)
    except Exception as exc:
        # namespace/name arrive from the request path and the Kubernetes error
        # echoes them back, so all three are sanitized before logging (CWE-117).
        logger.warning(
            "Could not resolve node placement for %s/%s: %s",
            sanitize_log_value(namespace),
            sanitize_log_value(name),
            sanitize_log_value(exc),
        )
        info = _empty_scheduling_info()
        info["node_lookup_error"] = str(exc)
        return info


@router.get("/{namespace}/{name}")
async def get_job(namespace: str, name: str) -> Response:
    """Get details of a specific Job, including where its pods were scheduled."""
    processor = _check_processor()
    _check_namespace(namespace, processor)

    try:
        job = await asyncio.to_thread(
            processor.batch_v1.read_namespaced_job, name=name, namespace=namespace
        )
        job_info = _parse_job_to_dict(job)
        scheduling = await asyncio.to_thread(_job_scheduling, processor, namespace, name)

        response = {
            "cluster_id": processor.cluster_id,
            "region": processor.region,
            "timestamp": datetime.now(UTC).isoformat(),
            **job_info,
            "scheduling": scheduling,
        }

        return JSONResponse(status_code=200, content=response)

    except Exception as e:
        if "NotFound" in str(e) or "404" in str(e):
            raise HTTPException(
                status_code=404, detail=f"Job '{name}' not found in namespace '{namespace}'"
            ) from e
        raise internal_server_error("getting job", e) from e


@router.get("/{namespace}/{name}/logs")
async def get_job_logs(
    namespace: str,
    name: str,
    container: str | None = Query(None, description="Container name (for multi-container pods)"),
    tail: int = Query(100, ge=1, le=10000, description="Number of lines from the end"),
    previous: bool = Query(False, description="Get logs from previous terminated container"),
    since_seconds: int | None = Query(
        None, ge=1, description="Only return logs newer than N seconds"
    ),
    timestamps: bool = Query(False, description="Include timestamps in log lines"),
) -> Response:
    """Get logs from a Job's pods."""
    from kubernetes.client.exceptions import ApiException as K8sApiException

    processor = _check_processor()
    _check_namespace(namespace, processor)

    try:
        try:
            await asyncio.to_thread(
                processor.batch_v1.read_namespaced_job, name=name, namespace=namespace
            )
        except K8sApiException as e:
            if e.status == 404:
                raise HTTPException(
                    status_code=404,
                    detail=f"Job '{name}' not found in namespace '{namespace}'",
                ) from e
            raise

        pods = await asyncio.to_thread(
            processor.core_v1.list_namespaced_pod,
            namespace=namespace,
            label_selector=f"job-name={name}",
        )

        if not pods.items:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"No pods found for job '{name}'. "
                    "The job may have completed and pods were cleaned up "
                    "(ttlSecondsAfterFinished). Use 'gco jobs get' to check job status."
                ),
            )

        sorted_pods = sorted(
            pods.items,
            key=lambda p: (
                present(p.metadata, "pod.metadata").creation_timestamp
                or datetime.min.replace(tzinfo=UTC)
            ),
            reverse=True,
        )
        pod = sorted_pods[0]
        pod_metadata = present(pod.metadata, "pod.metadata")

        pod_phase = pod.status.phase if pod.status else "Unknown"
        if pod_phase == "Pending":
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Pod '{pod_metadata.name}' is still Pending — logs are not yet available. "
                    "The node may still be provisioning. Use 'gco jobs events' to check."
                ),
            )

        log_kwargs: dict[str, Any] = {
            "name": pod_metadata.name,
            "namespace": namespace,
            "tail_lines": tail,
            "previous": previous,
            "timestamps": timestamps,
        }
        if container:
            log_kwargs["container"] = container
        if since_seconds:
            log_kwargs["since_seconds"] = since_seconds
        pod_spec = present(pod.spec, "pod.spec")

        node_name = getattr(pod_spec, "node_name", None)
        if isinstance(node_name, str) and node_name:
            node_problem = await asyncio.to_thread(_node_cannot_serve_logs, processor, node_name)
            if node_problem is not None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Logs of pod '{pod_metadata.name}' are {NODE_CANNOT_SERVE_LOGS}: "
                        f"node '{node_name}' {node_problem}, so the API server cannot read "
                        "them from its kubelet. The container's output is in CloudWatch "
                        "Logs, where 'gco jobs logs' reads it."
                    ),
                )

        try:
            logs = await asyncio.wait_for(
                asyncio.to_thread(_read_pod_log, processor, log_kwargs),
                timeout=POD_LOG_READ_TIMEOUT_SECONDS,
            )
        except TimeoutError as e:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"The API {POD_LOG_READ_TIMED_OUT} within {POD_LOG_READ_TIMEOUT_SECONDS}s "
                    f"(pod '{pod_metadata.name}'), which happens when the node's kubelet no "
                    "longer answers. The container's output is in CloudWatch Logs, where "
                    "'gco jobs logs' reads it."
                ),
            ) from e
        except K8sApiException as e:
            if e.status == 400:
                error_body = str(e.body) if e.body else str(e.reason)
                if "waiting" in error_body.lower() or "not found" in error_body.lower():
                    available = [c.name for c in pod_spec.containers]
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Logs not available: {error_body}. "
                            f"Pod phase: {pod_phase}. "
                            f"Available containers: {available}"
                        ),
                    ) from e
                raise HTTPException(status_code=400, detail=f"Bad request: {error_body}") from e
            raise

        available_containers = [c.name for c in pod_spec.containers]
        init_containers = [c.name for c in (pod_spec.init_containers or [])]

        response = {
            "cluster_id": processor.cluster_id,
            "region": processor.region,
            "timestamp": datetime.now(UTC).isoformat(),
            "job_name": name,
            "namespace": namespace,
            "pod_name": pod_metadata.name,
            "container": container or (available_containers[0] if available_containers else None),
            "available_containers": available_containers,
            "init_containers": init_containers,
            "previous": previous,
            "tail_lines": tail,
            "logs": logs,
        }

        return JSONResponse(status_code=200, content=response)

    except HTTPException:
        raise
    except K8sApiException as e:
        logger.error(f"Kubernetes API error getting job logs: {e.status} {e.reason}")
        raise HTTPException(
            status_code=502, detail=f"Kubernetes API error: {e.status} {e.reason}"
        ) from e
    except Exception as e:
        raise internal_server_error("getting job logs", e) from e


@router.get("/{namespace}/{name}/events")
async def get_job_events(namespace: str, name: str) -> Response:
    """Get events related to a Job: its own, its pods', and their nodes'.

    Covers every pod the Job has had within the event TTL — including pods an
    eviction already deleted — plus the Node and Karpenter NodeClaim each pod
    ran on, where the cause of a node's departure is published
    (``SpotInterrupted``, ``InstanceTerminating``, ``DisruptionTerminating``,
    …). Each event names its ``involvedObject.kind``; ``scope`` lists the
    pods, deleted pods, nodes and NodeClaims covered and any lookup that
    failed.
    """
    processor = _check_processor()
    _check_namespace(namespace, processor)

    try:
        collected = await asyncio.to_thread(
            _collect_job_events,
            processor.core_v1,
            processor.batch_v1,
            processor.custom_objects,
            namespace=namespace,
            job_name=name,
        )

        response = {
            "cluster_id": processor.cluster_id,
            "region": processor.region,
            "timestamp": datetime.now(UTC).isoformat(),
            "job_name": name,
            "namespace": namespace,
            "count": len(collected["events"]),
            "events": collected["events"],
            "scope": collected["scope"],
        }

        return JSONResponse(status_code=200, content=response)

    except Exception as e:
        raise internal_server_error("getting job events", e) from e


def _job_pod_terminations(
    processor: Any, namespace: str, name: str
) -> tuple[dict[str, Any] | None, str | None]:
    """How the Job's pods ended (``pod_terminations``), and why it is missing when it is.

    The records are on the Job, so they outlast the pods the list finds. A
    Job that is gone has none (and no error). Any other failed read is
    reported in the second value and never fails the pods read.
    """
    try:
        job = processor.batch_v1.read_namespaced_job(name=name, namespace=namespace)
    except Exception as exc:
        status = getattr(exc, "status", None)
        if status == 404:
            return None, None
        logger.warning(
            "Could not read the pod terminations of %s/%s: %s",
            sanitize_log_value(namespace),
            sanitize_log_value(name),
            sanitize_log_value(exc),
        )
        reason = getattr(exc, "reason", None)
        return None, f"Job read failed: {status or type(exc).__name__} {reason or ''}".strip()
    metadata = present(job.metadata, "job.metadata")
    return pod_terminations_summary(metadata.annotations, job_uid=metadata.uid), None


@router.get("/{namespace}/{name}/pods")
async def get_job_pods(namespace: str, name: str) -> Response:
    """Get pods belonging to a Job, with the hardware each one landed on.

    ``pod_terminations`` also covers the pods that no longer exist: how each
    pod that did not simply succeed ended, as the health monitor recorded it
    on the Job.
    """
    processor = _check_processor()
    _check_namespace(namespace, processor)

    try:
        pods = await asyncio.to_thread(
            processor.core_v1.list_namespaced_pod,
            namespace=namespace,
            label_selector=f"job-name={name}",
        )
        pod_list = [_parse_pod_to_dict(pod) for pod in pods.items]

        try:
            scheduling = await asyncio.to_thread(
                _collect_pod_scheduling, processor.core_v1, pods.items
            )
        except Exception as exc:  # pragma: no cover - collector swallows its own
            logger.warning(
                "Could not resolve node placement for %s/%s: %s",
                sanitize_log_value(namespace),
                sanitize_log_value(name),
                sanitize_log_value(exc),
            )
            scheduling = _empty_scheduling_info()
            scheduling["node_lookup_error"] = str(exc)

        terminations, terminations_error = await asyncio.to_thread(
            _job_pod_terminations, processor, namespace, name
        )
        # Denormalized onto each pod so a caller iterating pods does not have to
        # join against the scheduling block to answer "what did this pod run on".
        node_index = {node["name"]: node for node in scheduling["nodes"]}
        for pod_entry in pod_list:
            node = node_index.get(pod_entry.get("spec", {}).get("nodeName"))
            pod_entry["node"] = (
                {
                    "name": node["name"],
                    "instance_type": node["instance_type"],
                    "capacity_type": node["capacity_type"],
                    "labels": node["labels"],
                }
                if node
                else None
            )

        response = {
            "cluster_id": processor.cluster_id,
            "region": processor.region,
            "timestamp": datetime.now(UTC).isoformat(),
            "job_name": name,
            "namespace": namespace,
            "count": len(pod_list),
            "pods": pod_list,
            "scheduling": scheduling,
            "pod_terminations": terminations,
            "pod_terminations_error": terminations_error,
        }

        return JSONResponse(status_code=200, content=response)

    except Exception as e:
        raise internal_server_error("getting job pods", e) from e


@router.get("/{namespace}/{name}/pods/{pod_name}/logs")
async def get_pod_logs(
    namespace: str,
    name: str,
    pod_name: str,
    container: str | None = Query(None, description="Container name"),
    tail: int = Query(100, ge=1, le=10000, description="Number of lines from the end"),
    previous: bool = Query(False, description="Get logs from previous terminated container"),
) -> Response:
    """Get logs from a specific pod belonging to a Job."""
    processor = _check_processor()
    _check_namespace(namespace, processor)

    try:
        pod = await asyncio.to_thread(
            processor.core_v1.read_namespaced_pod, name=pod_name, namespace=namespace
        )
        job_name_label = (present(pod.metadata, "pod.metadata").labels or {}).get("job-name")
        if job_name_label != name:
            raise HTTPException(
                status_code=400, detail=f"Pod '{pod_name}' does not belong to job '{name}'"
            )

        log_kwargs: dict[str, Any] = {
            "name": pod_name,
            "namespace": namespace,
            "tail_lines": tail,
            "previous": previous,
        }
        if container:
            log_kwargs["container"] = container

        logs = await asyncio.to_thread(_read_pod_log, processor, log_kwargs)

        response = {
            "cluster_id": processor.cluster_id,
            "region": processor.region,
            "timestamp": datetime.now(UTC).isoformat(),
            "job_name": name,
            "namespace": namespace,
            "pod_name": pod_name,
            "container": container,
            "logs": logs,
        }

        return JSONResponse(status_code=200, content=response)

    except HTTPException:
        raise
    except Exception as e:
        if "NotFound" in str(e) or "404" in str(e):
            raise HTTPException(status_code=404, detail=f"Pod '{pod_name}' not found") from e
        raise internal_server_error("getting pod logs", e) from e


@router.get("/{namespace}/{name}/metrics")
async def get_job_metrics(namespace: str, name: str) -> Response:
    """Get resource usage metrics for a Job's pods."""
    processor = _check_processor()
    _check_namespace(namespace, processor)

    try:
        pods = await asyncio.to_thread(
            processor.core_v1.list_namespaced_pod,
            namespace=namespace,
            label_selector=f"job-name={name}",
        )

        if not pods.items:
            raise HTTPException(status_code=404, detail=f"No pods found for job '{name}'")

        pod_metrics = []
        total_cpu_millicores = 0
        total_memory_bytes = 0

        try:
            for pod in pods.items:
                pod_name = present(present(pod.metadata, "pod.metadata").name, "pod.metadata.name")
                try:
                    metrics = json_object(
                        await asyncio.to_thread(
                            processor.custom_objects.get_namespaced_custom_object,
                            group=METRICS_API_GROUP,
                            version=METRICS_API_VERSION,
                            namespace=namespace,
                            plural="pods",
                            name=pod_name,
                        ),
                        "the pod metrics",
                    )

                    containers_metrics = []
                    for container in metrics.get("containers") or []:
                        usage = container.get("usage") or {}
                        # metrics-server renders canonical quantities, which can
                        # carry any SI suffix ("2507348u", "1e9"); millicores are
                        # rounded up, as `kubectl top` (Quantity.MilliValue) does.
                        cpu_millicores = parse_cpu_millicores(usage.get("cpu"))
                        memory_bytes = parse_memory_bytes(usage.get("memory"))

                        total_cpu_millicores += cpu_millicores
                        total_memory_bytes += memory_bytes

                        containers_metrics.append(
                            {
                                "name": container.get("name"),
                                "cpu_millicores": cpu_millicores,
                                "memory_bytes": memory_bytes,
                                "memory_mib": round(memory_bytes / (1024 * 1024), 2),
                            }
                        )

                    pod_metrics.append({"pod_name": pod_name, "containers": containers_metrics})

                except Exception as e:
                    logger.warning(f"Could not get metrics for pod {pod_name}: {e}")
                    pod_metrics.append({"pod_name": pod_name, "error": "Metrics not available"})

        except Exception as e:
            logger.warning(f"Metrics API not available: {e}")

        response = {
            "cluster_id": processor.cluster_id,
            "region": processor.region,
            "timestamp": datetime.now(UTC).isoformat(),
            "job_name": name,
            "namespace": namespace,
            "summary": {
                "total_cpu_millicores": total_cpu_millicores,
                "total_memory_bytes": total_memory_bytes,
                "total_memory_mib": round(total_memory_bytes / (1024 * 1024), 2),
                "pod_count": len(pods.items),
            },
            "pods": pod_metrics,
        }

        return JSONResponse(status_code=200, content=response)

    except HTTPException:
        raise
    except Exception as e:
        raise internal_server_error("getting job metrics", e) from e


@router.delete("/{namespace}/{name}")
async def delete_job(
    namespace: str,
    name: str,
    expected_uid: str | None = Query(
        None,
        min_length=1,
        max_length=128,
        description="Optional immutable Kubernetes UID deletion precondition",
    ),
) -> Response:
    """Delete a Job, optionally requiring its immutable Kubernetes UID."""
    processor = _check_processor()
    _check_namespace(namespace, processor)

    try:
        delete_kwargs: dict[str, Any] = {
            "name": name,
            "namespace": namespace,
        }
        deleted_uid: str | None = None
        if expected_uid is not None:
            current = await asyncio.to_thread(
                processor.batch_v1.read_namespaced_job, name=name, namespace=namespace
            )
            deleted_uid = str(getattr(current.metadata, "uid", "") or "")
            if deleted_uid != expected_uid:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Job '{name}' UID changed; expected {expected_uid!r}, "
                        f"found {deleted_uid or 'unknown'!r}"
                    ),
                )
            delete_kwargs["body"] = kubernetes_client.V1DeleteOptions(
                propagation_policy="Background",
                preconditions=kubernetes_client.V1Preconditions(uid=expected_uid),
            )
        else:
            delete_kwargs["propagation_policy"] = "Background"
        await asyncio.to_thread(processor.batch_v1.delete_namespaced_job, **delete_kwargs)

        response = {
            "cluster_id": processor.cluster_id,
            "region": processor.region,
            "timestamp": datetime.now(UTC).isoformat(),
            "job_name": name,
            "namespace": namespace,
            "uid": deleted_uid,
            "status": "deleted",
            "message": "Job deleted successfully",
        }

        return JSONResponse(status_code=200, content=response)

    except HTTPException:
        raise
    except Exception as e:
        status = getattr(e, "status", None)
        if status == 409:
            raise HTTPException(
                status_code=409,
                detail=f"Job '{name}' changed before its UID-preconditioned delete",
            ) from e
        if status == 404 or "NotFound" in str(e) or "404" in str(e):
            raise HTTPException(
                status_code=404, detail=f"Job '{name}' not found in namespace '{namespace}'"
            ) from e
        raise internal_server_error("deleting job", e) from e


@router.delete("")
async def bulk_delete_jobs(request: BulkDeleteRequest) -> Response:
    """Bulk delete jobs based on filters."""

    processor = _check_processor()

    try:
        selector_requirements = _parse_exact_label_selector(request.label_selector)
        status_filter = request.status.value if request.status else None
        all_jobs = await processor.list_jobs(
            namespace=request.namespace, status_filter=status_filter
        )

        jobs_to_delete = []
        cutoff_time = None
        if request.older_than_days:
            cutoff_time = datetime.now(UTC) - timedelta(days=request.older_than_days)

        for job in all_jobs:
            if cutoff_time:
                created_str = job.get("metadata", {}).get("creationTimestamp")
                if created_str:
                    created = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                    # Kubernetes normally returns an aware RFC3339 timestamp,
                    # but older fixtures/clients may provide a naive value.
                    # Normalize both forms to aware UTC before comparison.
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=UTC)
                    else:
                        created = created.astimezone(UTC)
                    if created > cutoff_time:
                        continue

            if selector_requirements and not _labels_match(
                job.get("metadata", {}).get("labels", {}), selector_requirements
            ):
                continue

            jobs_to_delete.append(job)

        deleted_jobs = []
        failed_jobs = []

        if not request.dry_run:
            for job in jobs_to_delete:
                job_name = job.get("metadata", {}).get("name")
                job_namespace = job.get("metadata", {}).get("namespace")
                try:
                    await asyncio.to_thread(
                        processor.batch_v1.delete_namespaced_job,
                        name=job_name,
                        namespace=job_namespace,
                        propagation_policy="Background",
                    )
                    deleted_jobs.append({"name": job_name, "namespace": job_namespace})
                except Exception as e:
                    failed_jobs.append(
                        {"name": job_name, "namespace": job_namespace, "error": str(e)}
                    )

        response: dict[str, Any] = {
            "cluster_id": processor.cluster_id,
            "region": processor.region,
            "timestamp": datetime.now(UTC).isoformat(),
            "dry_run": request.dry_run,
            "total_matched": len(jobs_to_delete),
            "deleted_count": len(deleted_jobs),
            "failed_count": len(failed_jobs),
            "jobs": (
                [
                    {
                        "name": j.get("metadata", {}).get("name"),
                        "namespace": j.get("metadata", {}).get("namespace"),
                    }
                    for j in jobs_to_delete
                ]
                if request.dry_run
                else deleted_jobs
            ),
            "failed": failed_jobs if failed_jobs else None,
        }

        return JSONResponse(status_code=200, content=response)

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise internal_server_error("bulk deleting jobs", e) from e


@router.post("/{namespace}/{name}/retry")
async def retry_job(namespace: str, name: str) -> Response:
    """Retry a failed job by creating a new job from its spec."""
    processor = _check_processor()
    _check_namespace(namespace, processor)

    try:
        try:
            original_job = await asyncio.to_thread(_read_job_object, processor, name, namespace)
        except Exception as e:
            if "NotFound" in str(e) or "404" in str(e):
                raise HTTPException(
                    status_code=404, detail=f"Job '{name}' not found in namespace '{namespace}'"
                ) from e
            raise

        new_name = _retry_job_name(name, datetime.now(UTC))
        new_job_manifest = _retry_job_manifest(
            original_job, original_name=name, new_name=new_name, namespace=namespace
        )

        submission_request = ManifestSubmissionRequest(
            manifests=[new_job_manifest], namespace=namespace, dry_run=False, validate=True
        )

        result = await processor.process_manifest_submission(submission_request)

        response = {
            "cluster_id": processor.cluster_id,
            "region": processor.region,
            "timestamp": datetime.now(UTC).isoformat(),
            "original_job": name,
            "new_job": new_name,
            "namespace": namespace,
            "success": result.success,
            "message": (
                "Job retry created successfully" if result.success else "Failed to create retry job"
            ),
            "errors": result.errors,
        }

        status_code = 201 if result.success else 400
        return JSONResponse(status_code=status_code, content=response)

    except HTTPException:
        raise
    except Exception as e:
        raise internal_server_error("retrying job", e) from e
