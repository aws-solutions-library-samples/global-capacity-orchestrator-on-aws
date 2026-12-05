"""The pod-terminations probe: how Job pods ended stays on their Jobs after the pods are gone.

Run by the ``pod-terminations`` action against the first deployed Region. The
health monitor's recorder keeps, on each Job, how every pod of it that did not
simply succeed ended, and Get Job and Get Job Pods report it as
``pod_terminations`` (``docs/API.md``, Get Job). Two Jobs, submitted through
the GCO API, cover the two endings whose evidence EKS Auto Mode loses soonest:

* ``manifests/pod-terminations-oom-smoke-job.yaml`` runs a container that the
  kernel kills at its memory limit. The Job fails, and Get Job must report the
  pod as ``OOMKilled`` with exit code 137 on an EC2 instance, with the
  instance type, capacity type and zone the pods route placed it on. The probe
  then deletes the pod, as the pod garbage collector deletes the pods of a
  node that is gone (unless that already happened), and once Get Job Pods
  lists it no more, both routes must report the same record, with the
  deletion.
* ``manifests/pod-terminations-evict-smoke-job.yaml`` runs a pod until the
  probe evicts it through the Eviction API, which is how EKS Auto Mode drains
  the node of a reclaimed Spot instance. Once the pod is gone, its record must
  carry the ``DisruptionTarget`` reason ``EvictionByEvictionAPI`` and the exit
  code 143 the container exits with on the eviction's SIGTERM.

The deletion and the eviction carry the pod's UID as a precondition, so they
reach only the pod the record names. The records are an annotation on the Job,
which nothing expires: a read an hour later returns what these reads return.
A Job an interrupted earlier attempt left is deleted and submitted again, since
its pod may be gone already. The probe deletes both Jobs once every check
passes; a failed check leaves them for the report and the run's teardown.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from ..models import RunContext
from .cluster import KubectlError, KubectlRunner
from .jobs import (
    _delete_owned_job,
    _effective_job_identity,
    _get_owned_job,
    _job_pod_controller_uid,
    _job_status,
    _load_manifest,
    _read_owned_job_pods,
    _register_job,
    _submit_api_transport_job,
    _wait_for_owned_job_appearance,
    _wait_for_owned_job_terminal,
)

OOM_MANIFEST = "pod-terminations-oom-smoke-job.yaml"
EVICT_MANIFEST = "pod-terminations-evict-smoke-job.yaml"
OOM_PATH = "pod-terminations-oom"
EVICT_PATH = "pod-terminations-evict"

#: The container both manifests run.
CONTAINER = "smoke"

#: What each ending must leave in its record.
OOM_REASON = "OOMKilled"
OOM_EXIT_CODE = 137
EVICTION_REASON = "EvictionByEvictionAPI"
SIGTERM_EXIT_CODE = 143

#: The recorder writes a record seconds after the pod's last update. A replica
#: that takes the Lease over from one that stopped lists the pods first, up to
#: the Lease's 90 seconds later; this leaves a margin over both.
RECORD_TIMEOUT_SECONDS = 300

#: How long a deleted or evicted pod may take to leave the pods route: the
#: eviction's 10-second grace period, the kubelet's confirmation, a margin.
POD_GONE_TIMEOUT_SECONDS = 180

_KUBECTL_TIMEOUT_SECONDS = 60.0
_OUTPUT_LIMIT = 1_000

#: An EC2 instance ID, as a record's ``instance_id`` must be one.
_INSTANCE_ID = re.compile(r"i-[0-9a-f]{8}(?:[0-9a-f]{9})?")
_ZONE_LABEL = "topology.kubernetes.io/zone"

Record = dict[str, Any]


def _poll(
    ctx: RunContext,
    probe: Callable[[], Any],
    *,
    timeout: float,
    what: str,
) -> Any:
    """Call ``probe`` every poll interval until it returns something other than ``None``."""
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value is not None:
            return value
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{what} within {int(timeout)}s")
        time.sleep(ctx.settings.poll_interval_seconds)


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _job_name(record: dict[str, Any]) -> str:
    return _effective_job_identity(record)[0]


def _records(response: dict[str, Any]) -> list[Record]:
    """The records in a Get Job or Get Job Pods response's ``pod_terminations`` block."""
    pods = _dict(response.get("pod_terminations")).get("pods")
    return [item for item in pods if isinstance(item, dict)] if isinstance(pods, list) else []


def _named(records: list[Record], pod: str) -> Record | None:
    return next((entry for entry in records if entry.get("name") == pod), None)


def _container(statuses: object) -> dict[str, Any]:
    """The manifests' container among ``statuses``; ``{}`` when none has its name."""
    for entry in statuses if isinstance(statuses, list) else []:
        if isinstance(entry, dict) and entry.get("name") == CONTAINER:
            return entry
    return {}


def _record_container(record: Record) -> dict[str, Any]:
    return _container(record.get("containers"))


def _terminated(record: Record) -> bool:
    return _record_container(record).get("state") == "terminated"


def _pod_name(pod: dict[str, Any]) -> str:
    return str(_dict(pod.get("metadata")).get("name") or "")


def _owned_pods(ctx: RunContext, record: dict[str, Any]) -> list[dict[str, Any]]:
    """The pods Get Job Pods lists for the Job's own UID."""
    return [
        pod
        for pod in _read_owned_job_pods(ctx, record).get("pods") or []
        if isinstance(pod, dict) and _job_pod_controller_uid(pod) == record.get("uid")
    ]


def _await_record(
    ctx: RunContext,
    record: dict[str, Any],
    pick: Callable[[list[Record]], Record | None],
    *,
    what: str,
) -> Record:
    """Poll Get Job until ``pick`` finds a record; the records last seen on timeout."""
    seen: dict[str, Any] = {}

    def probe() -> Record | None:
        job = _get_owned_job(ctx, record)
        if job is None:
            raise RuntimeError(
                f"Job {_job_name(record)} disappeared before its pod termination records were read"
            )
        seen["records"] = _records(job)
        return pick(seen["records"])

    try:
        return dict(_poll(ctx, probe, timeout=RECORD_TIMEOUT_SECONDS, what=what))
    except TimeoutError as exc:
        raise TimeoutError(f"{exc}; records: {seen.get('records')}") from None


def _placement_problems(record: Record, pod: dict[str, Any] | None) -> list[str]:
    """What is wrong with the record's node facts, against the pods route's ``pod`` when listed."""
    problems: list[str] = []
    instance_id = record.get("instance_id")
    if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(instance_id):
        problems.append(f"instance_id {instance_id!r} is not an EC2 instance ID")
    for field in ("node", "instance_type", "capacity_type", "zone"):
        if not record.get(field):
            problems.append(f"no {field}")
    if pod is None:
        return problems
    node = _dict(pod.get("spec")).get("nodeName")
    placed = _dict(pod.get("node"))
    expected = {
        "node": node,
        "instance_type": placed.get("instance_type"),
        "capacity_type": placed.get("capacity_type"),
        "zone": _dict(placed.get("labels")).get(_ZONE_LABEL),
    }
    if isinstance(node, str) and _INSTANCE_ID.fullmatch(node):
        # EKS Auto Mode names its nodes after their instances.
        expected["instance_id"] = node
    for field, value in expected.items():
        if value and record.get(field) != value:
            problems.append(f"{field} {record.get(field)!r}, but the pods route says {value!r}")
    return problems


def _require(record: Record, problems: list[str], what: str) -> None:
    if problems:
        raise RuntimeError(f"{what}: " + "; ".join(problems) + f" (record: {record})")


def _mismatches(*checks: tuple[str, object, object]) -> list[str]:
    return [
        f"{label} {actual!r}, not {expected!r}"
        for label, actual, expected in checks
        if actual != expected
    ]


def _kubectl_with_body(
    kubectl: KubectlRunner,
    evidence: dict[str, Any],
    *argv: str,
    body: dict[str, Any],
) -> bool:
    """Run ``kubectl <argv> --filename -`` with ``body`` on stdin; ``False`` when the pod is gone."""
    code, stdout, stderr = kubectl(
        *argv, "--filename", "-", timeout=_KUBECTL_TIMEOUT_SECONDS, input=json.dumps(body)
    )
    if code == 0:
        return True
    if "(notfound)" in stderr.casefold().replace(" ", ""):
        return False
    evidence["last_kubectl_error"] = {
        "argv": list(argv),
        "returncode": code,
        "stdout": stdout[-_OUTPUT_LIMIT:],
        "stderr": stderr[-_OUTPUT_LIMIT:],
    }
    raise KubectlError(f"kubectl {argv[0]} failed with exit {code}: {stderr.strip()}")


def _pod_path(namespace: str, name: str) -> str:
    return f"/api/v1/namespaces/{quote(namespace, safe='')}/pods/{quote(name, safe='')}"


def delete_pod(
    kubectl: KubectlRunner, evidence: dict[str, Any], namespace: str, name: str, uid: str
) -> bool:
    """Delete the pod with this UID, as the pod garbage collector does once its node is gone.

    ``False`` when it was gone already.
    """
    body = {"apiVersion": "v1", "kind": "DeleteOptions", "preconditions": {"uid": uid}}
    return _kubectl_with_body(
        kubectl, evidence, "delete", f"--raw={_pod_path(namespace, name)}", body=body
    )


def evict_pod(
    kubectl: KubectlRunner, evidence: dict[str, Any], namespace: str, name: str, uid: str
) -> None:
    """Evict the pod with this UID through the Eviction API, as a node drain does."""
    body = {
        "apiVersion": "policy/v1",
        "kind": "Eviction",
        "metadata": {"name": name, "namespace": namespace},
        "deleteOptions": {"preconditions": {"uid": uid}},
    }
    path = f"{_pod_path(namespace, name)}/eviction"
    if not _kubectl_with_body(kubectl, evidence, "create", f"--raw={path}", body=body):
        raise RuntimeError(f"Pod {namespace}/{name} was gone before it could be evicted")


def _wait_until_listed_no_more(ctx: RunContext, record: dict[str, Any], pod: str) -> list[str]:
    """Poll Get Job Pods until it lists ``pod`` no more; the pods it still lists."""

    def probe() -> list[str] | None:
        names = [_pod_name(item) for item in _owned_pods(ctx, record)]
        return None if pod in names else names

    return list(
        _poll(ctx, probe, timeout=POD_GONE_TIMEOUT_SECONDS, what=f"Get Job Pods still lists {pod}")
    )


def _served_after_the_pod(ctx: RunContext, record: dict[str, Any], pod: str) -> Record:
    """``pod``'s record once it is gone: Get Job Pods must report what Get Job does."""
    job = _get_owned_job(ctx, record)
    if job is None:
        raise RuntimeError(f"Job {_job_name(record)} disappeared before its records were read")
    pods = _read_owned_job_pods(ctx, record)
    if pods.get("pod_terminations_error") is not None:
        raise RuntimeError(
            f"Get Job Pods could not read Job {_job_name(record)}'s records: "
            f"{pods.get('pod_terminations_error')}"
        )
    from_job = _named(_records(job), pod)
    if from_job is None:
        raise RuntimeError(f"Job {_job_name(record)} lost the record of {pod} once it was gone")
    from_pods = _named(_records(pods), pod)
    if from_pods != from_job:
        raise RuntimeError(
            f"Get Job Pods reports {pod} of Job {_job_name(record)} as {from_pods}, "
            f"but Get Job as {from_job}"
        )
    return from_job


def _submit_fresh(ctx: RunContext, *, manifest_filename: str, path: str) -> dict[str, Any]:
    """Submit the manifest's Job through the GCO API and wait for it to appear.

    A Job an interrupted earlier attempt left is deleted first: the probe
    deletes and evicts its pods, so that Job cannot be checked again.
    """
    _, name, namespace = _load_manifest(ctx, manifest_filename)
    previous = _register_job(
        ctx,
        name=name,
        namespace=namespace,
        execution_region=ctx.deployment_regions[0],
        path=path,
    )
    if previous.get("uid") and not previous.get("deleted"):
        _delete_owned_job(ctx, previous)
    record, _ = _submit_api_transport_job(ctx, manifest_filename=manifest_filename, path=path)
    _wait_for_owned_job_appearance(ctx, record)
    return record


def _oom_case(ctx: RunContext, kubectl: KubectlRunner, evidence: dict[str, Any]) -> dict[str, Any]:
    record = _submit_fresh(ctx, manifest_filename=OOM_MANIFEST, path=OOM_PATH)
    job = _job_name(record)
    case: dict[str, Any] = {"job": job, "uid": record.get("uid")}
    evidence["oom"] = case
    final, _ = _wait_for_owned_job_terminal(ctx, record)
    status = _job_status(final)
    if status != "failed":
        raise RuntimeError(
            f"Job {job} {status}, but its container should have been killed at its memory limit"
        )
    killed = _await_record(
        ctx,
        record,
        lambda records: next(
            (
                entry
                for entry in records
                if _terminated(entry) and _record_container(entry).get("reason") == OOM_REASON
            ),
            None,
        ),
        what=f"Job {job} recorded no {OOM_REASON} pod",
    )
    name = str(killed.get("name"))
    pod = next((item for item in _owned_pods(ctx, record) if _pod_name(item) == name), None)
    case.update(pod=name, listed_when_recorded=pod is not None, record_before_deletion=killed)
    _require(
        killed,
        _mismatches(
            ("phase", killed.get("phase"), "Failed"),
            ("exitCode", _record_container(killed).get("exitCode"), OOM_EXIT_CODE),
        )
        + _placement_problems(killed, pod),
        f"Job {job}'s record of {name}",
    )
    case["deleted_by_probe"] = delete_pod(
        kubectl, evidence, record["namespace"], name, str(killed.get("uid") or "")
    )
    case["pods_listed_after"] = _wait_until_listed_no_more(ctx, record, name)
    _await_record(
        ctx,
        record,
        lambda records: next(
            (entry for entry in records if entry.get("name") == name and entry.get("deleted_at")),
            None,
        ),
        what=f"Job {job} did not record the deletion of {name}",
    )
    after = _served_after_the_pod(ctx, record, name)
    _require(
        after,
        _mismatches(
            ("reason", _record_container(after).get("reason"), OOM_REASON),
            ("exitCode", _record_container(after).get("exitCode"), OOM_EXIT_CODE),
        ),
        f"Job {job}'s record of {name} once the pod was gone",
    )
    case["record"] = after
    return record


def _evict_case(
    ctx: RunContext, kubectl: KubectlRunner, evidence: dict[str, Any]
) -> dict[str, Any]:
    record = _submit_fresh(ctx, manifest_filename=EVICT_MANIFEST, path=EVICT_PATH)
    job = _job_name(record)
    case: dict[str, Any] = {"job": job, "uid": record.get("uid")}
    evidence["eviction"] = case

    def running() -> dict[str, Any] | None:
        return next(
            (
                pod
                for pod in _owned_pods(ctx, record)
                if _dict(pod.get("status")).get("phase") == "Running"
                and _container(_dict(pod.get("status")).get("containerStatuses")).get("state")
                == "running"
            ),
            None,
        )

    pod = _poll(
        ctx, running, timeout=ctx.settings.job_timeout_seconds, what=f"No pod of Job {job} ran"
    )
    name = _pod_name(pod)
    case["pod"] = name
    evict_pod(
        kubectl,
        evidence,
        record["namespace"],
        name,
        str(_dict(pod.get("metadata")).get("uid") or ""),
    )
    case["pods_listed_after"] = _wait_until_listed_no_more(ctx, record, name)
    final = _await_record(
        ctx,
        record,
        lambda records: next(
            (
                entry
                for entry in records
                if entry.get("name") == name and _terminated(entry) and entry.get("deleted_at")
            ),
            None,
        ),
        what=f"Job {job} recorded no final state for the evicted {name}",
    )
    _require(
        final,
        _mismatches(
            (
                "disruption_target.reason",
                _dict(final.get("disruption_target")).get("reason"),
                EVICTION_REASON,
            ),
            ("exitCode", _record_container(final).get("exitCode"), SIGTERM_EXIT_CODE),
        )
        + _placement_problems(final, pod),
        f"Job {job}'s record of the evicted {name}",
    )
    case["record"] = _served_after_the_pod(ctx, record, name)
    return record


def run_pod_terminations_probe(ctx: RunContext, kubectl: KubectlRunner) -> dict[str, Any]:
    """Run both cases and their record checks; return the evidence. Raises on any broken promise.

    A failed check leaves the Jobs, and their records, for the report and the
    run's teardown.
    """
    evidence: dict[str, Any] = {"region": ctx.deployment_regions[0]}
    records = {
        OOM_PATH: _oom_case(ctx, kubectl, evidence),
        EVICT_PATH: _evict_case(ctx, kubectl, evidence),
    }
    evidence["deletions"] = {path: _delete_owned_job(ctx, records[path]) for path in records}
    return evidence
