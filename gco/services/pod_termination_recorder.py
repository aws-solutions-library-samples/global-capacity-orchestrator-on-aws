"""Record how each pod of a Job ended on the Job, for as long as the Job exists.

Runs in the health monitor, on its own thread, in the replica holding the
pre-created ``gco-health-monitor-pod-terminations`` Lease (``02-rbac.yaml``).
The holder lists the pods the Job controller labels
(``batch.kubernetes.io/job-name``) once, then watches them from the list's
``resourceVersion``, resuming each later watch request from the last version
it processed (bookmarks keep that version current while nothing changes);
410 Gone, a version compacted away, lists again. Every pod event in a job
namespace (``ALLOWED_NAMESPACES``) goes through
:func:`gco.pod_terminations.termination_record`. A pod that ended, or began
ending, in anything but a clean success yields its facts, and they are merged
into the owning Job's ``gco.aws/pod-terminations`` annotation
:data:`FLUSH_DELAY_SECONDS` later (up to :data:`WATCH_TIMEOUT_SECONDS` more
when the watch request in flight is quiet), so the updates that come close
together (a container's exit, the pod's phase, its deletion) go out in one
write.

A node's facts (EC2 instance ID, instance type, capacity type, zone) are read
when a Job pod is first seen on it and remembered, so a pod whose node is
already gone when it ends, as after a node lost without a drain, still names
them.

Writes are JSON merge patches carrying the Job's ``resourceVersion``. A 409
(the Job changed since it was read, usually its status) reads the Job again
and merges again, and a stale former leader can never overwrite a newer
record. A write refused for good is dropped: 403 (the health monitor has no
Role in that namespace, logged once per namespace), 404 (the Job is gone),
422 (the Job's other annotations leave no room for the records, logged) or a
Job replaced by one of the same name. Any other failure is retried with
backoff. A pod that ended while no replica held the Lease, or between a 410
and the list after it, is recorded when the next list finds it, as long as it
still exists.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from kubernetes.client.exceptions import ApiException
from kubernetes.watch import Watch

from gco.pod_terminations import (
    POD_TERMINATIONS_ANNOTATION,
    NodeFacts,
    dump_records,
    fingerprint,
    job_owner,
    load_records,
    merge_records,
    node_facts,
    termination_record,
    unknown_node,
)
from gco.services.leader_lease import LeaseElector, LeaseOutcome
from gco.services.structured_logging import sanitize_log_value

logger = logging.getLogger(__name__)

#: The label the Job controller puts on every pod it creates.
JOB_POD_LABEL = "batch.kubernetes.io/job-name"

#: Server-side lifetime of one watch request. A record that arrives while a
#: request is quiet is written when the request ends, so this bounds how long
#: it waits past FLUSH_DELAY_SECONDS. Each request resumes from the last
#: version processed, which the API server serves from its watch cache.
WATCH_TIMEOUT_SECONDS = 5

#: How much longer than the request's own timeout the client waits on a
#: silent stream before it treats the connection as dead.
WATCH_READ_GRACE_SECONDS = 15

#: Events one watch request processes before the loop renews the Lease and
#: writes what is due.
WATCH_BATCH_LIMIT = 200

#: How long a pod's record waits for the updates that follow it before it is
#: written. A watch request made while records wait ends by then, and one in
#: flight ends at its next event after that, or at its timeout.
FLUSH_DELAY_SECONDS = 2.0

#: Pods per page of a list.
LIST_PAGE_SIZE = 500

#: How often a replica without the Lease checks it again.
STANDBY_POLL_SECONDS = 5.0

#: How often the holder renews the Lease. A busy watch ends a cycle every
#: WATCH_BATCH_LIMIT events; renewing on each would write the Lease far more
#: often than its 90-second duration needs.
RENEW_INTERVAL_SECONDS = 10.0

#: Backoff after a failed cycle, and before a failed write is tried again:
#: doubles from the first value up to the cap.
RETRY_BACKOFF_INITIAL_SECONDS = 1.0
RETRY_BACKOFF_MAX_SECONDS = 60.0

#: Reads and merge patches one write tries while the Job keeps changing (409).
WRITE_ATTEMPTS = 3

#: Bounds of what the recorder remembers between cycles.
NODE_CACHE_SIZE = 4096
WRITTEN_CACHE_SIZE = 20_000

#: A ``_written`` entry for a pod whose record was dropped because the Job had
#: too many: later updates of that pod are not recorded either.
_DROPPED = "dropped"


def _backoff_seconds(failures: int) -> float:
    """The delay after ``failures`` consecutive failures (``failures`` >= 1)."""
    return float(
        min(
            RETRY_BACKOFF_INITIAL_SECONDS * 2.0 ** (failures - 1),
            RETRY_BACKOFF_MAX_SECONDS,
        )
    )


def _api_message(exc: Exception) -> str:
    """The ``message`` of the Status an API error carries, else its reason."""
    try:
        message = json.loads(getattr(exc, "body", None) or "null").get("message")
    except TypeError, ValueError, AttributeError:
        message = None
    return str(message or getattr(exc, "reason", None) or exc)


def _json_body(response: Any) -> dict[str, Any]:
    """The JSON object of a response read with ``_preload_content=False``."""
    release_conn = getattr(response, "release_conn", None)
    try:
        body = json.loads(response.data)
    finally:
        if callable(release_conn):
            release_conn()
    if not isinstance(body, dict):
        raise TypeError(f"Kubernetes returned {type(body).__name__}, not a JSON object")
    return body


@dataclass
class _PendingJob:
    """Records waiting to be written onto one Job."""

    #: When the first of them arrived, or when a failed write may be retried,
    #: on the recorder's monotonic clock.
    due: float
    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    failures: int = 0


@dataclass
class CycleResult:
    """What one cycle did, for the log line and the tests."""

    held: bool = False
    #: Pods the cycle's list returned, or ``None`` when it watched instead.
    listed: int | None = None
    events: int = 0
    recorded: list[str] = field(default_factory=list)
    written: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class PodTerminationRecorder:
    """The elected writer of pod termination records onto Jobs."""

    def __init__(
        self,
        core_v1: Any,
        batch_v1: Any,
        coordination_v1: Any,
        *,
        elector: LeaseElector,
        job_namespaces: Collection[str],
        request_timeout: int = 30,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.core_v1 = core_v1
        self.batch_v1 = batch_v1
        self.coordination_v1 = coordination_v1
        self.elector = elector
        self.job_namespaces = frozenset(job_namespaces)
        self.request_timeout = request_timeout
        self._clock = clock
        self._monotonic = monotonic
        self._leader = False
        # When this replica last renewed the Lease, on the monotonic clock.
        self._renewed_at: float | None = None
        # Where the next watch request resumes; None means list first.
        self._resource_version: str | None = None
        # Facts of the nodes Job pods were seen on, most recently used last.
        self._nodes: OrderedDict[str, NodeFacts] = OrderedDict()
        # The fingerprint of each pod's record as last written (or _DROPPED),
        # so the updates that do not change a record write nothing.
        self._written: OrderedDict[str, str] = OrderedDict()
        # Records waiting to be written, per (namespace, Job name, Job UID).
        self._pending: dict[tuple[str, str, str], _PendingJob] = {}
        # Namespaces whose Jobs this service account may not read or patch.
        self._refused_namespaces: set[str] = set()
        self._failures = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._watch: Watch | None = None

    # ── Lifecycle ──────────────────────────────────────────────────────

    def start(self) -> None:
        """Run the recorder on a daemon thread until :meth:`stop`."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="pod-termination-recorder", daemon=True
        )
        self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        """Stop the loop, write what is pending if it ends in time, and release the Lease.

        The thread ends at its next check: at once while it waits, or when the
        watch request in flight returns. It is a daemon thread, so one still
        waiting on a watch after ``timeout`` never holds the process up; the
        Lease is released either way, so the other replica takes over at once.
        """
        self._stop.set()
        watch = self._watch
        if watch is not None:
            watch.stop()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        if self._leader:
            self.elector.release(self.coordination_v1)
            self._leader = False
            self._renewed_at = None

    def _run(self) -> None:
        while not self._stop.is_set():
            started = self._monotonic()
            result = self.run_cycle()
            if not result.held:
                delay = STANDBY_POLL_SECONDS
            elif self._failures:
                delay = _backoff_seconds(self._failures)
            elif result.listed is None and not result.events:
                # A watch request the server ended without events has already
                # waited its timeout; this only bounds the loop when a server
                # or proxy closes watch requests at once.
                delay = max(0.0, 1.0 - (self._monotonic() - started))
            else:
                delay = 0.0
            if delay:
                self._stop.wait(delay)
        if self._leader:
            self._flush(CycleResult(held=True), force=True)

    def run_cycle(self) -> CycleResult:
        """One cycle: hold the Lease, list or watch, write what is due. Never raises."""
        result = CycleResult()
        try:
            now = self._monotonic()
            if (
                self._leader
                and self._renewed_at is not None
                and now - self._renewed_at < RENEW_INTERVAL_SECONDS
            ):
                outcome = LeaseOutcome.RENEWED
            else:
                outcome = self.elector.try_acquire(self.coordination_v1)
                if outcome.held:
                    self._renewed_at = now
            held = outcome.held
            if outcome is LeaseOutcome.ACQUIRED or (held and not self._leader):
                logger.info("Pod termination recorder became the writer; listing Job pods")
                self._begin_tenure()
            elif not held and self._leader:
                logger.warning("Pod termination recorder lost its Lease; standing by")
                self._end_tenure()
            self._leader = held
            result.held = held
            if not held:
                return result
            if self._resource_version is None:
                self._list(result)
            else:
                self._watch_batch(result)
            self._flush(result)
            self._failures = 0
        except Exception as exc:
            self._failures += 1
            result.errors.append(f"{type(exc).__name__}: {exc}")
            logger.warning(
                "Pod termination recording failed (retrying): %s", sanitize_log_value(exc)
            )
        if result.written:
            logger.info("Pod terminations recorded on %s", ", ".join(result.written))
        return result

    def _begin_tenure(self) -> None:
        """A new hold starts from a list; what an earlier hold remembered may be stale."""
        self._resource_version = None
        self._written.clear()
        self._pending.clear()

    def _end_tenure(self) -> None:
        """The new holder lists again; this replica's pending records are its to write."""
        self._resource_version = None
        self._pending.clear()

    # ── Reading pods ───────────────────────────────────────────────────

    def _list(self, result: CycleResult) -> None:
        """List every Job pod, record the ended ones, and remember where to watch from."""
        self._remember_nodes()
        listed = 0
        resource_version: str | None = None
        page_token: str | None = None
        while True:
            kwargs: dict[str, Any] = {
                "label_selector": JOB_POD_LABEL,
                "limit": LIST_PAGE_SIZE,
                "_preload_content": False,
                "_request_timeout": self.request_timeout,
            }
            if page_token:
                kwargs["_continue"] = page_token
            page = _json_body(self.core_v1.list_pod_for_all_namespaces(**kwargs))
            metadata = page.get("metadata") or {}
            resource_version = resource_version or metadata.get("resourceVersion")
            for pod in page.get("items") or []:
                if isinstance(pod, Mapping):
                    self._observe("ADDED", pod, result)
                    listed += 1
            page_token = metadata.get("continue")
            if not page_token:
                break
        if not isinstance(resource_version, str) or not resource_version:
            raise RuntimeError("the pod list carried no resourceVersion")
        self._resource_version = resource_version
        result.listed = listed

    def _due(self) -> float | None:
        """When the first waiting record is due, on the monotonic clock; ``None`` when none waits."""
        return min((pending.due for pending in self._pending.values()), default=None)

    def _watch_batch(self, result: CycleResult) -> None:
        """Process the next events, resuming from the last version processed.

        While records wait to be written the request ends when the first of
        them is due, so a write never waits on a quiet watch, and a busy one
        ends at the first event after a record falls due.
        """
        timeout = WATCH_TIMEOUT_SECONDS
        due = self._due()
        if due is not None:
            timeout = max(1, min(timeout, math.ceil(due - self._monotonic())))
        watch = Watch()
        self._watch = watch
        progress = self._resource_version
        stream = watch.stream(
            self.core_v1.list_pod_for_all_namespaces,
            label_selector=JOB_POD_LABEL,
            resource_version=progress,
            allow_watch_bookmarks=True,
            timeout_seconds=timeout,
            _request_timeout=(self.request_timeout, timeout + WATCH_READ_GRACE_SECONDS),
        )
        try:
            for event in stream:
                if self._stop.is_set():
                    break
                kind = event.get("type")
                pod = event.get("raw_object")
                if kind != "BOOKMARK" and isinstance(pod, Mapping):
                    self._observe(str(kind), pod, result)
                    result.events += 1
                progress = watch.resource_version or progress
                due = self._due()
                if result.events >= WATCH_BATCH_LIMIT or (
                    due is not None and due <= self._monotonic()
                ):
                    break
        except Exception as exc:
            if self._stop.is_set():
                # stop() shut the connection down under the read.
                return
            if not isinstance(exc, ApiException) or exc.status != 410:
                raise
            logger.warning(
                "Pod watch resourceVersion %s expired (410 Gone); listing Job pods again",
                sanitize_log_value(progress),
            )
            self._resource_version = None
            return
        finally:
            # Ends the request now, not when the generator is collected.
            stream.close()
            self._watch = None
        self._resource_version = progress

    def _observe(self, kind: str, pod: Mapping[str, Any], result: CycleResult) -> None:
        """Queue the record of one pod event when it says something new."""
        metadata = pod.get("metadata") or {}
        namespace = metadata.get("namespace")
        if namespace not in self.job_namespaces:
            return
        owner = job_owner(pod)
        if owner is None:
            return
        node_name = (pod.get("spec") or {}).get("nodeName")
        node = self._node(node_name) if isinstance(node_name, str) and node_name else None
        record = termination_record(
            pod, node=node, deleted=kind == "DELETED", observed_at=self._clock()
        )
        if record is None:
            return
        uid = record["uid"]
        facts = fingerprint(record)
        if self._written.get(uid) in (facts, _DROPPED):
            return
        key = (str(namespace), owner[0], owner[1])
        pending = self._pending.get(key)
        if pending is None:
            pending = self._pending[key] = _PendingJob(due=self._monotonic() + FLUSH_DELAY_SECONDS)
        queued = pending.records.get(uid)
        if queued is not None and fingerprint(queued) == facts:
            return
        pending.records[uid] = record
        result.recorded.append(f"{namespace}/{owner[0]}: {record['name']}")

    # ── Nodes ──────────────────────────────────────────────────────────

    def _cache_node(self, facts: NodeFacts) -> NodeFacts:
        self._nodes[facts.name] = facts
        self._nodes.move_to_end(facts.name)
        while len(self._nodes) > NODE_CACHE_SIZE:
            self._nodes.popitem(last=False)
        return facts

    def _remember_nodes(self) -> None:
        """Learn every current node in one list, so a new holder needs no read per node."""
        try:
            body = _json_body(
                self.core_v1.list_node(
                    _preload_content=False, _request_timeout=self.request_timeout
                )
            )
        except Exception as exc:
            logger.warning(
                "Could not list nodes; reading them one at a time: %s", sanitize_log_value(exc)
            )
            return
        for node in body.get("items") or []:
            facts = node_facts(node) if isinstance(node, Mapping) else None
            if facts is not None:
                self._cache_node(facts)

    def _node(self, name: str) -> NodeFacts:
        """The facts of the node ``name``, read on first use and remembered."""
        cached = self._nodes.get(name)
        if cached is not None:
            self._nodes.move_to_end(name)
            return cached
        try:
            body = _json_body(
                self.core_v1.read_node(
                    name, _preload_content=False, _request_timeout=self.request_timeout
                )
            )
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                # Gone for good: remember what its name says.
                return self._cache_node(unknown_node(name))
            logger.debug("Could not read node %s: %s", sanitize_log_value(name), exc)
            return unknown_node(name)
        return self._cache_node(node_facts(body) or unknown_node(name))

    # ── Writing records ────────────────────────────────────────────────

    def _remember_written(self, uid: str, value: str) -> None:
        self._written[uid] = value
        self._written.move_to_end(uid)
        while len(self._written) > WRITTEN_CACHE_SIZE:
            self._written.popitem(last=False)

    def _flush(self, result: CycleResult, *, force: bool = False) -> None:
        """Write each Job's waiting records once they are due (all of them with ``force``)."""
        now = self._monotonic()
        for key in list(self._pending):
            pending = self._pending[key]
            if not force and pending.due > now:
                continue
            dropped = self._write(key, pending.records, result)
            if dropped is None:
                pending.failures += 1
                pending.due = now + _backoff_seconds(pending.failures)
                continue
            for uid, record in pending.records.items():
                self._remember_written(uid, fingerprint(record))
            for uid in dropped:
                self._remember_written(uid, _DROPPED)
            del self._pending[key]

    def _note_refusal(self, namespace: str) -> None:
        """Log once per namespace that the Role there is missing."""
        if namespace in self._refused_namespaces:
            return
        self._refused_namespaces.add(namespace)
        logger.warning(
            "The health monitor may not read or patch Jobs in %s, so how their pods ended is "
            "not recorded; bind gco-health-monitor-keep-warm-records there "
            "(docs/TROUBLESHOOTING.md, A Failed Job's Pods Are Gone)",
            sanitize_log_value(namespace),
        )

    def _write(
        self,
        key: tuple[str, str, str],
        records: Mapping[str, Mapping[str, Any]],
        result: CycleResult,
    ) -> list[str] | None:
        """Merge ``records`` into the Job; the UIDs it dropped, or ``None`` to retry later.

        A refusal that will not change (403, 404, a replaced Job) settles the
        records with nothing dropped, as does a merge that changes nothing.
        """
        namespace, name, job_uid = key
        for _attempt in range(WRITE_ATTEMPTS):
            try:
                job = self.batch_v1.read_namespaced_job(
                    name, namespace, _request_timeout=self.request_timeout
                )
            except Exception as exc:
                return self._refused(namespace, name, exc, result)
            metadata = job.metadata
            if metadata.uid != job_uid:
                # The pods belonged to an earlier Job of the same name.
                return []
            existing, omitted = load_records(metadata.annotations, job_uid=job_uid)
            merged, dropped = merge_records(existing, records.values(), job_uid=job_uid)
            if merged == existing and not dropped:
                return []
            body = {
                "metadata": {
                    "resourceVersion": metadata.resource_version,
                    "annotations": {
                        POD_TERMINATIONS_ANNOTATION: dump_records(
                            job_uid, merged, omitted + len(dropped)
                        )
                    },
                }
            }
            try:
                self.batch_v1.patch_namespaced_job(
                    name,
                    namespace,
                    body=body,
                    _content_type="application/merge-patch+json",
                    _request_timeout=self.request_timeout,
                )
            except Exception as exc:
                if getattr(exc, "status", None) == 409:
                    continue
                return self._refused(namespace, name, exc, result)
            result.written.append(f"{namespace}/{name}")
            return dropped
        result.errors.append(f"{namespace}/{name}: still changing after {WRITE_ATTEMPTS} reads")
        return None

    def _refused(
        self, namespace: str, name: str, exc: Exception, result: CycleResult
    ) -> list[str] | None:
        """Settle a refused read or write (``[]``) when retrying cannot help, else ``None``.

        A 422 is the API server refusing the Job as patched, which happens
        when its other annotations leave no room for the records (a Job's
        annotations share 256 KiB); the same write would be refused again.
        """
        status = getattr(exc, "status", None)
        if status == 403:
            self._note_refusal(namespace)
            return []
        if status == 404:
            return []
        if status == 422:
            logger.warning(
                "Kubernetes refused the pod termination records of Job %s/%s: %s",
                sanitize_log_value(namespace),
                sanitize_log_value(name),
                sanitize_log_value(_api_message(exc)),
            )
            return []
        result.errors.append(f"{namespace}/{name}: {status or type(exc).__name__}")
        return None
