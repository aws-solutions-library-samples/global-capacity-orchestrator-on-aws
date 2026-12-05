"""How each pod of a Job ended, kept on the Job for as long as the Job exists.

A terminated container's reason and exit code live on the Pod object, and a
pod's events last about an hour (the API server's event TTL). On EKS Auto Mode
a pod goes with its node a few minutes after it ends: the node is consolidated
or reclaimed, and the pod garbage collector deletes the pods that were bound to
it. A Job read after that shows ``status.failed`` and nothing about why each pod
failed.

The health monitor's elected recorder
(:mod:`gco.services.pod_termination_recorder`) watches the Jobs' pods and keeps,
for every pod that did not simply succeed, the facts it ended with: its phase
and the node it ran on, with that node's EC2 instance ID, instance type,
capacity type and zone; each container's reason, exit code, signal, start and
finish; and the pod's ``DisruptionTarget`` condition. They live in the Job's
``gco.aws/pod-terminations`` annotation as JSON, so they last as long as the
Job, after the pod, its node and its events are gone. Get Job and Get Job Pods
serve them as ``pod_terminations`` (:func:`pod_terminations_summary`).

A pod is recorded when it ends in anything but a clean success: phase
``Failed`` (``OOMKilled``, ``Error``, a kubelet eviction, ...), deletion or a
disruption before it succeeded (an eviction for a Spot reclaim or a
consolidation, a Job's deadline or failure deleting its other pods,
preemption), or a container the kubelet restarted in place. A pod that
succeeded with none of those is not recorded, because ``status.succeeded``
already says how it ended.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from gco.hyperpod_config import CAPACITY_PROVIDER_HYPERPOD, CAPACITY_PROVIDER_LABEL
from gco.keep_warm import format_time, parse_time

#: The Job annotation that holds the records, as JSON:
#: ``{"job_uid": ..., "pods": [record, ...], "omitted": n}``.
POD_TERMINATIONS_ANNOTATION = "gco.aws/pod-terminations"

#: Records kept per Job. Past this the records of the pods that ended first
#: give way, and ``omitted`` counts them.
MAX_RECORDS = 100

#: Upper bound of the annotation value in bytes, enforced the same way. A Job's
#: annotations share one 256 KiB budget, and these records take a quarter of it
#: at most.
MAX_ANNOTATION_BYTES = 64 * 1024

#: Pod status and condition messages are kept to this many characters.
MAX_MESSAGE_CHARS = 512

#: The pod phases a pod does not leave.
TERMINAL_PHASES = frozenset({"Succeeded", "Failed"})

#: The labels a Node's placement facts come from.
INSTANCE_TYPE_LABEL = "node.kubernetes.io/instance-type"
CAPACITY_TYPE_LABEL = "karpenter.sh/capacity-type"
ZONE_LABEL = "topology.kubernetes.io/zone"

#: An EC2 instance ID at the end of a provider ID (``aws:///us-east-1a/i-0123...``)
#: or a node name: EKS Auto Mode names its nodes after their instances, and
#: SageMaker HyperPod names them ``hyperpod-i-...``.
_INSTANCE_ID_RE = re.compile(r"(?:^|[/-])(i-[0-9a-f]{8}(?:[0-9a-f]{9})?)$")

#: The top-level fields of a served record, in order.
RECORD_FIELDS = (
    "name",
    "uid",
    "phase",
    "reason",
    "message",
    "node",
    "instance_id",
    "instance_type",
    "capacity_type",
    "zone",
    "start_time",
    "ended_at",
    "deleted_at",
    "disruption_target",
    "containers",
    "init_containers",
    "observed_at",
)

#: The fields of a container in a served record, as the pods routes name them.
CONTAINER_FIELDS = (
    "name",
    "state",
    "reason",
    "exitCode",
    "signal",
    "startedAt",
    "finishedAt",
    "restartCount",
    "lastState",
)

#: The fields of a terminated state (a container's own, or its ``lastState``).
TERMINATED_FIELDS = ("reason", "exitCode", "signal", "startedAt", "finishedAt")

_CONTAINER_STATES = ("terminated", "running", "waiting")
_RECORD_STRINGS = (
    "name",
    "uid",
    "phase",
    "reason",
    "message",
    "node",
    "instance_id",
    "instance_type",
    "capacity_type",
    "zone",
    "start_time",
    "ended_at",
    "deleted_at",
    "observed_at",
)


@dataclass(frozen=True)
class NodeFacts:
    """What a record says about the node a pod ran on."""

    name: str
    instance_id: str | None = None
    instance_type: str | None = None
    capacity_type: str | None = None
    zone: str | None = None


def instance_id(*candidates: object) -> str | None:
    """The EC2 instance ID the first candidate that names one ends with, else ``None``."""
    for candidate in candidates:
        if isinstance(candidate, str):
            match = _INSTANCE_ID_RE.search(candidate)
            if match:
                return match.group(1)
    return None


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _string(value: object, *, limit: int | None = None) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value[:limit] if limit is not None else value


def _integer(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _time(value: object) -> str | None:
    """A Kubernetes time as :func:`format_time` writes it, or ``None`` when unreadable."""
    moment = parse_time(value)
    return format_time(moment) if moment is not None else None


def node_facts(node: Mapping[str, Any]) -> NodeFacts | None:
    """The placement facts of a Node as the API server returns it (JSON); ``None`` without a name."""
    metadata = _mapping(node.get("metadata"))
    name = _string(metadata.get("name"))
    if name is None:
        return None
    labels = {
        key: value
        for key, value in _mapping(metadata.get("labels")).items()
        if isinstance(key, str) and isinstance(value, str)
    }
    capacity_type = labels.get(CAPACITY_TYPE_LABEL)
    if not capacity_type and labels.get(CAPACITY_PROVIDER_LABEL) == CAPACITY_PROVIDER_HYPERPOD:
        capacity_type = CAPACITY_PROVIDER_HYPERPOD
    return NodeFacts(
        name=name,
        instance_id=instance_id(_mapping(node.get("spec")).get("providerID"), name),
        instance_type=labels.get(INSTANCE_TYPE_LABEL) or None,
        capacity_type=capacity_type or None,
        zone=labels.get(ZONE_LABEL) or None,
    )


def unknown_node(name: str) -> NodeFacts:
    """A node that could not be read: only what its name says."""
    return NodeFacts(name=name, instance_id=instance_id(name))


def job_owner(pod: Mapping[str, Any]) -> tuple[str, str] | None:
    """The ``(name, uid)`` of the Job that owns ``pod``, else ``None``."""
    for item in _mapping(pod.get("metadata")).get("ownerReferences") or []:
        owner = _mapping(item)
        name = _string(owner.get("name"))
        uid = _string(owner.get("uid"))
        if (
            owner.get("kind") == "Job"
            and owner.get("apiVersion") == "batch/v1"
            and name is not None
            and uid is not None
        ):
            return name, uid
    return None


def _terminated(state: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "reason": _string(state.get("reason"), limit=MAX_MESSAGE_CHARS),
        "exitCode": _integer(state.get("exitCode")),
        "signal": _integer(state.get("signal")),
        "startedAt": _time(state.get("startedAt")),
        "finishedAt": _time(state.get("finishedAt")),
    }


def _compact(entry: Mapping[str, Any]) -> dict[str, Any]:
    """``entry`` without the fields that are ``None`` or empty; the stored form."""
    return {key: value for key, value in entry.items() if value is not None and value != []}


def _container(status: Mapping[str, Any]) -> dict[str, Any]:
    """One container status reduced to how it ended (or what it was doing)."""
    state = _mapping(status.get("state"))
    entry: dict[str, Any] = {
        "name": _string(status.get("name")),
        "restartCount": _integer(status.get("restartCount")),
    }
    terminated = state.get("terminated")
    running = state.get("running")
    waiting = state.get("waiting")
    if isinstance(terminated, Mapping):
        entry.update(state="terminated", **_terminated(terminated))
    elif isinstance(running, Mapping):
        entry.update(state="running", startedAt=_time(running.get("startedAt")))
    elif isinstance(waiting, Mapping):
        entry.update(
            state="waiting", reason=_string(waiting.get("reason"), limit=MAX_MESSAGE_CHARS)
        )
    last = _mapping(status.get("lastState")).get("terminated")
    if isinstance(last, Mapping):
        entry["lastState"] = _compact(_terminated(last))
    return _compact(entry)


def _disruption_target(status: Mapping[str, Any]) -> dict[str, Any] | None:
    """The pod's ``DisruptionTarget`` condition while it is ``True``, else ``None``."""
    for item in status.get("conditions") or []:
        condition = _mapping(item)
        if condition.get("type") == "DisruptionTarget" and condition.get("status") == "True":
            return _compact(
                {
                    "reason": _string(condition.get("reason"), limit=MAX_MESSAGE_CHARS),
                    "message": _string(condition.get("message"), limit=MAX_MESSAGE_CHARS),
                    "since": _time(condition.get("lastTransitionTime")),
                }
            )
    return None


def termination_record(
    pod: Mapping[str, Any],
    *,
    node: NodeFacts | None,
    deleted: bool,
    observed_at: datetime,
) -> dict[str, Any] | None:
    """The record of a pod that ended, or began ending, other than by succeeding.

    ``pod`` is the Pod as the API server returns it (JSON), and ``deleted`` says
    it came from a watch's ``DELETED`` event (``deleted_at`` is then when it was
    seen, should the object carry no ``deletionTimestamp``). ``node`` is what is
    known about the node in ``spec.nodeName`` (:func:`node_facts`); without it
    the record still takes the instance ID from the node's name when the name
    is one.

    ``None`` for a pod that is still running or waiting and for a clean success
    (phase ``Succeeded`` with no ``DisruptionTarget`` and no container
    restart). ``ended_at`` is the last container's finish, else when the
    disruption began, else the pod's ``deletionTimestamp`` (the end of the
    grace period its deletion gave it), else ``observed_at``. The record is in
    its stored form, without the fields that are unknown.
    """
    metadata = _mapping(pod.get("metadata"))
    spec = _mapping(pod.get("spec"))
    status = _mapping(pod.get("status"))
    name = _string(metadata.get("name"))
    uid = _string(metadata.get("uid"))
    if name is None or uid is None:
        return None
    phase = _string(status.get("phase"))
    deleted_at = _time(metadata.get("deletionTimestamp"))
    if deleted and deleted_at is None:
        # A deletion whose object carried no timestamp: when it was seen.
        deleted_at = format_time(observed_at)
    disruption = _disruption_target(status)
    if not (phase in TERMINAL_PHASES or deleted_at or disruption or deleted):
        return None
    containers = [
        _container(item)
        for item in status.get("containerStatuses") or []
        if isinstance(item, Mapping)
    ]
    init_containers = [
        _container(item)
        for item in status.get("initContainerStatuses") or []
        if isinstance(item, Mapping)
    ]
    restarted = any(entry.get("restartCount", 0) > 0 for entry in containers + init_containers)
    if phase == "Succeeded" and disruption is None and not restarted:
        return None
    finishes = [
        entry["finishedAt"] for entry in containers + init_containers if entry.get("finishedAt")
    ]
    ended_at = (
        max(finishes, key=_sort_time)
        if finishes
        else (disruption or {}).get("since") or deleted_at or format_time(observed_at)
    )
    node_name = _string(spec.get("nodeName"))
    facts = node if node is not None and node.name == node_name else None
    if facts is None and node_name is not None:
        facts = unknown_node(node_name)
    return _compact(
        {
            "name": name,
            "uid": uid,
            "phase": phase,
            "reason": _string(status.get("reason"), limit=MAX_MESSAGE_CHARS),
            "message": _string(status.get("message"), limit=MAX_MESSAGE_CHARS),
            "node": node_name,
            "instance_id": facts.instance_id if facts else None,
            "instance_type": facts.instance_type if facts else None,
            "capacity_type": facts.capacity_type if facts else None,
            "zone": facts.zone if facts else None,
            "start_time": _time(status.get("startTime")),
            "ended_at": ended_at,
            "deleted_at": deleted_at,
            "disruption_target": disruption,
            "containers": containers,
            "init_containers": init_containers,
            "observed_at": format_time(observed_at),
        }
    )


def fingerprint(record: Mapping[str, Any]) -> str:
    """What a record says, without when it was observed: equal for equal facts."""
    facts = {key: value for key, value in record.items() if key != "observed_at"}
    encoded = json.dumps(facts, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.blake2b(encoded, digest_size=12).hexdigest()


def _sort_time(value: object) -> datetime:
    return parse_time(value) or datetime.min.replace(tzinfo=UTC)


def _order(record: Mapping[str, Any]) -> tuple[datetime, str]:
    return _sort_time(record.get("ended_at")), str(record.get("name") or "")


def dump_records(job_uid: str, records: list[dict[str, Any]], omitted: int) -> str:
    """The annotation value for ``records``, oldest first."""
    return json.dumps(
        {"job_uid": job_uid, "pods": records, "omitted": omitted},
        sort_keys=True,
        separators=(",", ":"),
    )


def merge_records(
    existing: Iterable[Mapping[str, Any]],
    incoming: Iterable[Mapping[str, Any]],
    *,
    job_uid: str,
    max_records: int = MAX_RECORDS,
    max_bytes: int = MAX_ANNOTATION_BYTES,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fold ``incoming`` into ``existing`` by pod UID; return the kept records and the dropped UIDs.

    A later record of a pod replaces the fields it knows and keeps the others.
    One that adds no fact leaves the record as it was, ``observed_at``
    included, so ``observed_at`` says when the latest facts were first seen and
    a pod seen again (by a new Lease holder's list) changes nothing. The
    records are ordered by ``ended_at``; past ``max_records``, or past
    ``max_bytes`` once serialized (with :func:`dump_records`), the pods that
    ended first are dropped.
    """
    by_uid: dict[str, dict[str, Any]] = {}
    for record in existing:
        by_uid[str(record["uid"])] = dict(record)
    for record in incoming:
        uid = str(record["uid"])
        previous = by_uid.get(uid)
        combined = {**(previous or {}), **record}
        if previous is None or fingerprint(combined) != fingerprint(previous):
            by_uid[uid] = combined
    records = sorted(by_uid.values(), key=_order)
    dropped: list[str] = []
    while len(records) > max_records:
        dropped.append(str(records.pop(0)["uid"]))
    while records and len(dump_records(job_uid, records, 0).encode("utf-8")) > max_bytes:
        dropped.append(str(records.pop(0)["uid"]))
    return records, dropped


def load_records(
    annotations: Mapping[str, Any] | None, *, job_uid: str | None
) -> tuple[list[dict[str, Any]], int]:
    """The records in a Job's annotation, and how many were omitted; ``([], 0)`` when none.

    Only the records written for this Job count: an annotation another Job's
    records were copied in with (a retry, an exported manifest) carries that
    Job's UID and is ignored. Malformed entries are skipped, so a hand-edited
    or truncated annotation never turns a Job read into an error.
    """
    raw = _mapping(annotations).get(POD_TERMINATIONS_ANNOTATION)
    if not isinstance(raw, str) or job_uid is None:
        return [], 0
    try:
        parsed = json.loads(raw)
    except ValueError:
        return [], 0
    if not isinstance(parsed, dict) or parsed.get("job_uid") != job_uid:
        return [], 0
    pods = parsed.get("pods")
    records = [
        dict(entry)
        for entry in (pods if isinstance(pods, list) else [])
        if isinstance(entry, dict)
        and isinstance(entry.get("uid"), str)
        and isinstance(entry.get("name"), str)
    ]
    omitted = _integer(parsed.get("omitted"))
    return records, omitted if omitted is not None and omitted > 0 else 0


def _served_terminated(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "reason": _string(entry.get("reason")),
        "exitCode": _integer(entry.get("exitCode")),
        "signal": _integer(entry.get("signal")),
        "startedAt": _string(entry.get("startedAt")),
        "finishedAt": _string(entry.get("finishedAt")),
    }


def _served_container(entry: Mapping[str, Any]) -> dict[str, Any]:
    state = entry.get("state")
    last = entry.get("lastState")
    return {
        "name": _string(entry.get("name")),
        "state": state if state in _CONTAINER_STATES else None,
        **_served_terminated(entry),
        "restartCount": _integer(entry.get("restartCount")),
        "lastState": _served_terminated(last) if isinstance(last, Mapping) else None,
    }


def served_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """A stored record with every field present (``None`` when unknown) and type-checked."""
    served: dict[str, Any] = {field: _string(record.get(field)) for field in _RECORD_STRINGS}
    disruption = record.get("disruption_target")
    served["disruption_target"] = (
        {
            "reason": _string(disruption.get("reason")),
            "message": _string(disruption.get("message")),
            "since": _string(disruption.get("since")),
        }
        if isinstance(disruption, Mapping)
        else None
    )
    for field in ("containers", "init_containers"):
        entries = record.get(field)
        served[field] = [
            _served_container(entry)
            for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, Mapping)
        ]
    return {field: served[field] for field in RECORD_FIELDS}


def pod_terminations_summary(
    annotations: Mapping[str, Any] | None, *, job_uid: str | None
) -> dict[str, Any] | None:
    """What Get Job and Get Job Pods report: the records, oldest first, and the omitted count.

    ``None`` when the Job has no record, which is also what a Region whose
    health monitor predates the records reports.
    """
    records, omitted = load_records(annotations, job_uid=job_uid)
    if not records and not omitted:
        return None
    return {"pods": [served_record(record) for record in records], "omitted": omitted}


def without_records(annotations: Mapping[str, Any] | None) -> dict[str, Any]:
    """A Job's annotations without the records, which the responses carry parsed instead."""
    return {
        key: value
        for key, value in _mapping(annotations).items()
        if key != POD_TERMINATIONS_ANNOTATION
    }
