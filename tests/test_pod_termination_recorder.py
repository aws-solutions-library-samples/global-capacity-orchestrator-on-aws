"""The health monitor's pod termination recorder
(`gco/services/pod_termination_recorder.py`) against fake clients that apply
its merge patches and check their resourceVersion: a list records the Job pods
that ended other than by succeeding (not running pods, clean successes, pods
outside the job namespaces or without a Job), a record waits for the updates
that follow it and goes out in one write, a watch event updates it, a pod whose
node is gone keeps the node facts seen while it ran, equal facts write nothing;
409s read again (and back off when they persist), 403 is logged once and
settled, a 422 (no room among the Job's annotations) is logged with its Status
message and settled, a vanished or replaced Job settles, the cap's dropped pods
stay dropped; the Lease (standby, a new holder lists again, a lost Lease drops
what waited, renewal at most every few seconds), 410 Gone lists again, another
error backs off, the batch limit, the shorter watch while records wait and the
busy one that ends once a record is due, a stop that breaks the read in flight,
list pages and a list without a version, the node and written-record caches;
the thread's start, stop (final write, Lease released) and delays; and the
health monitor's wiring: its own Lease from the environment, and the lifespan
starting and stopping it.

The recorder keeps how each Job pod ended on the Job, so these tests drive its
cycles against fakes and read back exactly what Get Job would report.
"""

from __future__ import annotations

import json
import logging
import types
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from kubernetes.client.exceptions import ApiException

from gco.pod_terminations import load_records
from gco.services import pod_termination_recorder as ptr
from gco.services.leader_lease import LeaseOutcome

NOW = datetime(2026, 1, 15, 14, 5, 0, tzinfo=UTC)
INSTANCE = "i-0123456789abcdef0"


# ── Fakes ──────────────────────────────────────────────────────────────


class FakeResponse:
    def __init__(self, body: Any) -> None:
        self.data = json.dumps(body).encode("utf-8")
        self.released = False

    def release_conn(self) -> None:
        self.released = True


def _node(name: str = INSTANCE, *, capacity: str = "spot") -> dict[str, Any]:
    return {
        "metadata": {
            "name": name,
            "labels": {
                "node.kubernetes.io/instance-type": "g6e.xlarge",
                "karpenter.sh/capacity-type": capacity,
                "topology.kubernetes.io/zone": "us-east-1b",
            },
        },
        "spec": {"providerID": f"aws:///us-east-1b/{INSTANCE}"},
    }


def _pod(
    name: str = "trial-1-abcde",
    *,
    uid: str | None = None,
    namespace: str = "gco-jobs",
    phase: str = "Failed",
    node: str | None = INSTANCE,
    job: str | None = "trial-1",
    job_uid: str = "job-uid-1",
    reason: str = "OOMKilled",
    exit_code: int = 137,
    deletion: str | None = None,
    disruption: bool = False,
) -> dict[str, Any]:
    owners = (
        [{"apiVersion": "batch/v1", "kind": "Job", "name": job, "uid": job_uid}]
        if job is not None
        else []
    )
    if phase == "Running":
        state: dict[str, Any] = {"running": {"startedAt": "2026-01-15T10:20:01Z"}}
    else:
        state = {
            "terminated": {
                "reason": reason,
                "exitCode": exit_code,
                "startedAt": "2026-01-15T10:20:01Z",
                "finishedAt": "2026-01-15T10:24:12Z",
            }
        }
    metadata: dict[str, Any] = {
        "name": name,
        "namespace": namespace,
        "uid": uid or f"uid-{name}",
        "ownerReferences": owners,
    }
    if deletion:
        metadata["deletionTimestamp"] = deletion
    conditions = []
    if disruption:
        conditions.append(
            {
                "type": "DisruptionTarget",
                "status": "True",
                "reason": "EvictionByEvictionAPI",
                "message": "Eviction API: evicting",
                "lastTransitionTime": "2026-01-15T11:02:10Z",
            }
        )
    return {
        "metadata": metadata,
        "spec": {"nodeName": node} if node else {},
        "status": {
            "phase": phase,
            "conditions": conditions,
            "containerStatuses": [{"name": "main", "restartCount": 0, "state": state}],
        },
    }


class FakeCore:
    """Pods in list pages, and the nodes a list or read returns."""

    def __init__(self, pages: list[dict[str, Any]] | None = None) -> None:
        self.pages = pages if pages is not None else [_page([])]
        self.nodes: dict[str, dict[str, Any]] = {INSTANCE: _node()}
        self.node_errors: dict[str, Exception] = {}
        self.list_node_error: Exception | None = None
        self.list_calls: list[dict[str, Any]] = []
        self.node_reads: list[str] = []

    def list_pod_for_all_namespaces(self, **kwargs: Any) -> FakeResponse:
        self.list_calls.append(kwargs)
        return FakeResponse(self.pages.pop(0))

    def list_node(self, **kwargs: Any) -> FakeResponse:
        if self.list_node_error is not None:
            raise self.list_node_error
        return FakeResponse({"items": [*self.nodes.values(), "junk", {"metadata": {}}]})

    def read_node(self, name: str, **kwargs: Any) -> FakeResponse:
        self.node_reads.append(name)
        if name in self.node_errors:
            raise self.node_errors[name]
        if name not in self.nodes:
            raise ApiException(status=404, reason="Not Found")
        return FakeResponse(self.nodes[name])


def _page(pods: list[Any], *, rv: str | None = "100", token: str | None = None) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    if rv is not None:
        metadata["resourceVersion"] = rv
    if token is not None:
        metadata["continue"] = token
    return {"metadata": metadata, "items": pods}


class FakeBatch:
    """Jobs that take JSON merge patches carrying their resourceVersion."""

    def __init__(self) -> None:
        self.jobs: dict[tuple[str, str], types.SimpleNamespace] = {}
        self.read_errors: list[Exception] = []
        self.patch_errors: list[Exception] = []
        self.patches: list[dict[str, Any]] = []
        self.reads = 0

    def add(self, name: str = "trial-1", *, uid: str = "job-uid-1", annotations=None) -> None:
        self.jobs[("gco-jobs", name)] = types.SimpleNamespace(
            metadata=types.SimpleNamespace(
                name=name,
                namespace="gco-jobs",
                uid=uid,
                annotations=dict(annotations or {}),
                resource_version="1",
            )
        )

    def read_namespaced_job(self, name: str, namespace: str, **kwargs: Any) -> Any:
        self.reads += 1
        if self.read_errors:
            raise self.read_errors.pop(0)
        job = self.jobs.get((namespace, name))
        if job is None:
            raise ApiException(status=404, reason="Not Found")
        return types.SimpleNamespace(metadata=types.SimpleNamespace(**vars(job.metadata)))

    def patch_namespaced_job(self, name: str, namespace: str, *, body: Any, **kwargs: Any) -> None:
        assert kwargs["_content_type"] == "application/merge-patch+json"
        if self.patch_errors:
            raise self.patch_errors.pop(0)
        job = self.jobs[(namespace, name)]
        if body["metadata"]["resourceVersion"] != job.metadata.resource_version:
            raise ApiException(status=409, reason="Conflict")
        self.patches.append(body)
        job.metadata.annotations.update(body["metadata"]["annotations"])
        job.metadata.resource_version = str(int(job.metadata.resource_version) + 1)

    def records(self, name: str = "trial-1") -> tuple[list[dict[str, Any]], int]:
        job = self.jobs[("gco-jobs", name)]
        return load_records(job.metadata.annotations, job_uid=job.metadata.uid)


class FakeElector:
    def __init__(self, outcomes: list[LeaseOutcome] | None = None) -> None:
        self.outcomes = outcomes
        self.attempts = 0
        self.released = 0
        self.identity = types.SimpleNamespace(holder="health-monitor-0")

    def try_acquire(self, coordination_v1: Any) -> LeaseOutcome:
        self.attempts += 1
        if self.outcomes:
            return self.outcomes.pop(0)
        return LeaseOutcome.RENEWED if self.attempts > 1 else LeaseOutcome.ACQUIRED

    def release(self, coordination_v1: Any) -> bool:
        self.released += 1
        return True


class FakeWatch:
    """A watch request that yields the next scripted batch, or raises it."""

    script: list[Any] = []
    instances: list[FakeWatch] = []

    def __init__(self) -> None:
        self.resource_version: str | None = None
        self.stopped = False
        self.kwargs: dict[str, Any] = {}
        FakeWatch.instances.append(self)

    def stream(self, func: Any, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        self.resource_version = kwargs.get("resource_version")
        batch = FakeWatch.script.pop(0) if FakeWatch.script else []
        if isinstance(batch, Exception):
            raise batch
        for kind, pod, version in batch:
            if version is not None:
                self.resource_version = version
            yield {"type": kind, "raw_object": pod, "object": None}
            if self.stopped:
                return

    def stop(self) -> None:
        self.stopped = True


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _fake_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeWatch.script = []
    FakeWatch.instances = []
    monkeypatch.setattr(ptr, "Watch", FakeWatch)


def _recorder(
    core: FakeCore | None = None,
    batch: FakeBatch | None = None,
    elector: FakeElector | None = None,
    clock: Clock | None = None,
) -> tuple[ptr.PodTerminationRecorder, FakeCore, FakeBatch, Clock]:
    core = core or FakeCore()
    batch = batch or FakeBatch()
    clock = clock or Clock()
    recorder = ptr.PodTerminationRecorder(
        core,
        batch,
        object(),
        elector=elector or FakeElector(),  # type: ignore[arg-type]
        job_namespaces={"gco-jobs"},
        clock=lambda: NOW,
        monotonic=clock,
    )
    return recorder, core, batch, clock


def _later(clock: Clock, seconds: float = ptr.FLUSH_DELAY_SECONDS + 0.5) -> None:
    clock.now += seconds


# ── Recording ──────────────────────────────────────────────────────────


class TestRecording:
    def test_a_list_records_the_pods_that_ended_other_than_by_succeeding(self) -> None:
        pods = [
            _pod("trial-1-oom"),
            _pod("trial-1-ok", phase="Succeeded", reason="Completed", exit_code=0),
            _pod("trial-1-run", phase="Running"),
            _pod("other-ns", namespace="kube-system"),
            _pod("bare", job=None),
            "junk",
        ]
        recorder, _, batch, clock = _recorder(FakeCore([_page(pods)]))
        batch.add()
        first = recorder.run_cycle()
        assert first.held and first.listed == 5
        assert first.recorded == ["gco-jobs/trial-1: trial-1-oom"]
        assert batch.patches == []  # waits for the updates that follow
        _later(clock)
        second = recorder.run_cycle()
        assert second.written == ["gco-jobs/trial-1"]
        records, omitted = batch.records()
        assert omitted == 0
        (record,) = records
        assert record["name"] == "trial-1-oom"
        assert record["instance_id"] == INSTANCE
        assert record["instance_type"] == "g6e.xlarge"
        assert record["containers"][0]["reason"] == "OOMKilled"
        assert record["containers"][0]["exitCode"] == 137

    def test_a_drain_and_the_deletion_after_it_go_out_in_one_write(self) -> None:
        recorder, _, batch, clock = _recorder()
        batch.add()
        recorder.run_cycle()  # list (nothing ended yet)
        draining = _pod(
            "trial-1-a", phase="Running", deletion="2026-01-15T11:02:10Z", disruption=True
        )
        exited = _pod(
            "trial-1-a",
            reason="Error",
            exit_code=143,
            deletion="2026-01-15T11:02:10Z",
            disruption=True,
        )
        FakeWatch.script = [
            [("MODIFIED", draining, "101"), ("MODIFIED", exited, "102"), ("DELETED", exited, "103")]
        ]
        _later(clock)
        result = recorder.run_cycle()
        assert result.events == 3
        assert result.recorded == ["gco-jobs/trial-1: trial-1-a"] * 2
        assert batch.patches == []
        _later(clock)
        recorder.run_cycle()
        assert len(batch.patches) == 1
        (record,) = batch.records()[0]
        assert record["disruption_target"]["reason"] == "EvictionByEvictionAPI"
        assert record["containers"][0]["exitCode"] == 143
        assert record["deleted_at"] == "2026-01-15T11:02:10Z"
        assert recorder._resource_version == "103"

    def test_a_pod_whose_node_is_gone_keeps_the_facts_seen_while_it_ran(self) -> None:
        core = FakeCore([_page([_pod("trial-1-a", phase="Running")])])
        recorder, core, batch, clock = _recorder(core)
        batch.add()
        recorder.run_cycle()
        del core.nodes[INSTANCE]  # the node is reclaimed before the pod ends
        FakeWatch.script = [[("DELETED", _pod("trial-1-a"), "101")]]
        recorder.run_cycle()
        _later(clock)
        recorder.run_cycle()
        (record,) = batch.records()[0]
        assert record["instance_type"] == "g6e.xlarge"
        assert record["capacity_type"] == "spot"
        assert core.node_reads == []  # learned from the list

    def test_a_node_first_seen_in_an_event_is_read_once(self) -> None:
        core = FakeCore()
        core.list_node_error = RuntimeError("list refused")
        core.nodes["n2"] = _node("n2", capacity="on-demand")
        recorder, core, batch, clock = _recorder(core)
        batch.add()
        recorder.run_cycle()
        FakeWatch.script = [
            [
                ("MODIFIED", _pod("trial-1-a", node="n2", phase="Running"), "101"),
                ("MODIFIED", _pod("trial-1-a", node="n2"), "102"),
            ]
        ]
        recorder.run_cycle()
        assert core.node_reads == ["n2"]
        _later(clock)
        recorder.run_cycle()
        assert batch.records()[0][0]["capacity_type"] == "on-demand"

    def test_a_node_that_cannot_be_read_still_names_its_instance(self) -> None:
        core = FakeCore()
        core.nodes = {}
        core.node_errors["i-0aaaaaaaaaaaaaaaa"] = RuntimeError("timeout")
        recorder, core, batch, clock = _recorder(core)
        batch.add()
        recorder.run_cycle()
        FakeWatch.script = [
            [
                ("MODIFIED", _pod("trial-1-a", node="i-0aaaaaaaaaaaaaaaa"), "101"),
                ("MODIFIED", _pod("trial-1-b", node="i-0aaaaaaaaaaaaaaaa"), "102"),
                ("MODIFIED", _pod("trial-1-c", node="gone"), "103"),
                ("MODIFIED", _pod("trial-1-d", node="gone"), "104"),
            ]
        ]
        recorder.run_cycle()
        # A failed read is tried again; a node that is gone is remembered as gone.
        assert core.node_reads == ["i-0aaaaaaaaaaaaaaaa", "i-0aaaaaaaaaaaaaaaa", "gone"]
        _later(clock)
        recorder.run_cycle()
        by_name = {record["name"]: record for record in batch.records()[0]}
        assert by_name["trial-1-a"]["instance_id"] == "i-0aaaaaaaaaaaaaaaa"
        assert "instance_type" not in by_name["trial-1-a"]
        assert "instance_id" not in by_name["trial-1-c"]

    def test_a_node_without_a_name_in_its_body_is_unknown(self) -> None:
        core = FakeCore()
        core.nodes = {"weird": {"metadata": {}}}
        recorder, core, batch, _ = _recorder(core)
        batch.add()
        recorder.run_cycle()
        FakeWatch.script = [[("MODIFIED", _pod("trial-1-a", node="weird"), "101")]]
        recorder.run_cycle()
        assert recorder._nodes["weird"].instance_type is None

    def test_equal_facts_are_not_written_again(self) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod()])]))
        batch.add()
        recorder.run_cycle()
        FakeWatch.script = [[("MODIFIED", _pod(), "101")]]
        _later(clock)
        recorder.run_cycle()
        assert len(batch.patches) == 1
        FakeWatch.script = [[("MODIFIED", _pod(), "102")]]
        assert recorder.run_cycle().recorded == []
        _later(clock)
        recorder.run_cycle()
        assert len(batch.patches) == 1
        # The deletion is a new fact: one more write, dated by the deletion.
        deleted = _pod(deletion="2026-01-15T11:00:00Z")
        FakeWatch.script = [[("MODIFIED", deleted, "104"), ("DELETED", deleted, "105")]]
        assert recorder.run_cycle().recorded == ["gco-jobs/trial-1: trial-1-abcde"]
        _later(clock)
        recorder.run_cycle()
        assert len(batch.patches) == 2
        assert batch.records()[0][0]["deleted_at"] == "2026-01-15T11:00:00Z"

    def test_a_record_already_waiting_is_replaced_only_by_new_facts(self) -> None:
        recorder, _, batch, _ = _recorder()
        batch.add()
        recorder.run_cycle()
        FakeWatch.script = [[("MODIFIED", _pod(), "101"), ("MODIFIED", _pod(), "102")]]
        result = recorder.run_cycle()
        assert result.recorded == ["gco-jobs/trial-1: trial-1-abcde"]

    def test_records_already_on_the_job_are_kept(self) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod("trial-1-a")])]))
        batch.add()
        recorder.run_cycle()
        _later(clock)
        recorder.run_cycle()
        FakeWatch.script = [[("MODIFIED", _pod("trial-1-b"), "101")]]
        recorder.run_cycle()
        _later(clock)
        recorder.run_cycle()
        assert sorted(record["name"] for record in batch.records()[0]) == ["trial-1-a", "trial-1-b"]


# ── Writes ─────────────────────────────────────────────────────────────


def _queued(recorder: ptr.PodTerminationRecorder, batch: FakeBatch, clock: Clock) -> None:
    """List one ended pod and make its record due."""
    recorder._resource_version = None
    recorder.run_cycle()
    _later(clock)


class TestWrites:
    def test_a_conflict_reads_the_job_again(self) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod()])]))
        batch.add()
        _queued(recorder, batch, clock)
        batch.patch_errors = [ApiException(status=409, reason="Conflict")]
        result = recorder.run_cycle()
        assert result.written == ["gco-jobs/trial-1"]
        assert batch.reads == 2

    def test_a_job_that_keeps_changing_is_retried_later(self) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod()])]))
        batch.add()
        _queued(recorder, batch, clock)
        batch.patch_errors = [ApiException(status=409, reason="Conflict")] * ptr.WRITE_ATTEMPTS
        result = recorder.run_cycle()
        assert result.errors == ["gco-jobs/trial-1: still changing after 3 reads"]
        pending = recorder._pending[("gco-jobs", "trial-1", "job-uid-1")]
        assert pending.failures == 1
        assert pending.due == pytest.approx(clock.now + ptr.RETRY_BACKOFF_INITIAL_SECONDS)
        # The watch request ends when the retry is due.
        recorder.run_cycle()
        assert FakeWatch.instances[-1].kwargs["timeout_seconds"] == 1
        _later(clock)
        assert recorder.run_cycle().written == ["gco-jobs/trial-1"]

    def test_a_failed_read_is_retried_later(self) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod()])]))
        batch.add()
        _queued(recorder, batch, clock)
        batch.read_errors = [RuntimeError("connection reset")]
        result = recorder.run_cycle()
        assert result.errors == ["gco-jobs/trial-1: RuntimeError"]
        assert recorder._pending

    def test_a_failed_patch_is_retried_later(self) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod()])]))
        batch.add()
        _queued(recorder, batch, clock)
        batch.patch_errors = [ApiException(status=500, reason="Internal")]
        assert recorder.run_cycle().errors == ["gco-jobs/trial-1: 500"]
        assert recorder._pending

    @pytest.mark.parametrize("where", ["read", "patch"])
    def test_a_refused_namespace_is_logged_once_and_settled(
        self, where: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        pods = [_pod("trial-1-a"), _pod("trial-2-a", job="trial-2", job_uid="job-uid-2")]
        recorder, _, batch, clock = _recorder(FakeCore([_page(pods)]))
        batch.add()
        batch.add("trial-2", uid="job-uid-2")
        _queued(recorder, batch, clock)
        refusal = ApiException(status=403, reason="Forbidden")
        if where == "read":
            batch.read_errors = [refusal, refusal]
        else:
            batch.patch_errors = [refusal, refusal]
        with caplog.at_level(logging.WARNING):
            result = recorder.run_cycle()
        assert result.errors == []
        assert recorder._pending == {}
        assert caplog.text.count("may not read or patch Jobs in gco-jobs") == 1

    @pytest.mark.parametrize("where", ["read", "patch"])
    def test_a_job_that_is_gone_is_settled(self, where: str) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod()])]))
        batch.add()
        _queued(recorder, batch, clock)
        if where == "read":
            del batch.jobs[("gco-jobs", "trial-1")]
        else:
            batch.patch_errors = [ApiException(status=404, reason="Not Found")]
        result = recorder.run_cycle()
        assert result.errors == [] and result.written == []
        assert recorder._pending == {}

    def test_a_job_with_no_room_for_the_records_is_settled(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod()])]))
        batch.add()
        _queued(recorder, batch, clock)
        refusal = ApiException(status=422, reason="Unprocessable Entity")
        refusal.body = json.dumps(
            {
                "kind": "Status",
                "message": 'Job.batch "trial-1" is invalid: metadata.annotations: Too long',
            }
        )
        batch.patch_errors = [refusal]
        with caplog.at_level(logging.WARNING):
            result = recorder.run_cycle()
        assert result.errors == [] and result.written == []
        assert recorder._pending == {}
        assert "records of Job gco-jobs/trial-1: Job.batch" in caplog.text
        assert "metadata.annotations: Too long" in caplog.text

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ('{"message": "too long"}', "too long"),
            ('{"kind": "Status"}', "Unprocessable Entity"),
            ("not json", "Unprocessable Entity"),
            ("[1]", "Unprocessable Entity"),
            (None, "Unprocessable Entity"),
            (42, "Unprocessable Entity"),
        ],
    )
    def test_an_api_error_names_its_status_message(self, body: Any, expected: str) -> None:
        error = ApiException(status=422, reason="Unprocessable Entity")
        error.body = body
        assert ptr._api_message(error) == expected
        assert ptr._api_message(RuntimeError("plain")) == "plain"

    def test_a_job_replaced_by_one_of_the_same_name_gets_nothing(self) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod()])]))
        batch.add(uid="a-newer-job")
        _queued(recorder, batch, clock)
        result = recorder.run_cycle()
        assert result.written == [] and batch.patches == []
        assert recorder._pending == {}

    def test_a_merge_that_changes_nothing_writes_nothing(self) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod()])]))
        batch.add()
        _queued(recorder, batch, clock)
        recorder.run_cycle()
        assert len(batch.patches) == 1
        # A new holder lists again, later, and finds the same pod already recorded.
        recorder._begin_tenure()
        recorder._clock = lambda: NOW + timedelta(hours=1)
        recorder.core_v1.pages = [_page([_pod()])]
        _queued(recorder, batch, clock)
        assert recorder.run_cycle().written == []
        assert len(batch.patches) == 1
        assert [record["observed_at"] for record in batch.records()[0]] == ["2026-01-15T14:05:00Z"]

    def test_the_pods_dropped_past_the_cap_stay_dropped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ptr,
            "merge_records",
            lambda existing, incoming, *, job_uid: (list(incoming)[1:], ["uid-trial-1-a"]),
        )
        pods = [_pod("trial-1-a"), _pod("trial-1-b")]
        recorder, _, batch, clock = _recorder(FakeCore([_page(pods)]))
        batch.add()
        _queued(recorder, batch, clock)
        recorder.run_cycle()
        records, omitted = batch.records()
        assert [record["name"] for record in records] == ["trial-1-b"]
        assert omitted == 1
        assert recorder._written["uid-trial-1-a"] == ptr._DROPPED
        FakeWatch.script = [
            [("DELETED", _pod("trial-1-a", deletion="2026-01-15T11:00:00Z"), "102")]
        ]
        assert recorder.run_cycle().recorded == []

    def test_the_written_records_are_remembered_within_a_bound(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ptr, "WRITTEN_CACHE_SIZE", 2)
        pods = [_pod(f"trial-1-{i}") for i in range(3)]
        recorder, _, batch, clock = _recorder(FakeCore([_page(pods)]))
        batch.add()
        _queued(recorder, batch, clock)
        recorder.run_cycle()
        assert list(recorder._written) == ["uid-trial-1-1", "uid-trial-1-2"]


# ── Lease, list and watch ──────────────────────────────────────────────


class TestLeaseListAndWatch:
    def test_a_replica_without_the_lease_reads_and_writes_nothing(self) -> None:
        recorder, core, batch, _ = _recorder(elector=FakeElector([LeaseOutcome.NOT_HELD]))
        result = recorder.run_cycle()
        assert not result.held
        assert core.list_calls == [] and batch.reads == 0

    def test_a_lost_lease_drops_what_waited(self, caplog: pytest.LogCaptureFixture) -> None:
        elector = FakeElector([LeaseOutcome.ACQUIRED, LeaseOutcome.NOT_HELD])
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod()])]), elector=elector)
        batch.add()
        recorder.run_cycle()
        assert recorder._pending
        clock.now += ptr.RENEW_INTERVAL_SECONDS
        with caplog.at_level(logging.WARNING):
            result = recorder.run_cycle()
        assert not result.held
        assert recorder._pending == {} and recorder._resource_version is None
        assert "lost its Lease" in caplog.text

    def test_a_hold_this_replica_did_not_know_about_lists_again(self) -> None:
        elector = FakeElector([LeaseOutcome.RENEWED])
        recorder, core, _, _ = _recorder(elector=elector)
        recorder._resource_version = "55"
        recorder._written["x"] = "y"
        result = recorder.run_cycle()
        assert result.listed == 0
        assert len(core.list_calls) == 1 and "x" not in recorder._written

    def test_the_lease_is_renewed_at_most_every_few_seconds(self) -> None:
        elector = FakeElector()
        recorder, _, _, clock = _recorder(elector=elector)
        recorder.run_cycle()
        recorder.run_cycle()
        assert elector.attempts == 1
        clock.now += ptr.RENEW_INTERVAL_SECONDS
        recorder.run_cycle()
        assert elector.attempts == 2

    def test_a_watch_resumes_from_the_list_and_carries_bookmarks(self) -> None:
        recorder, _, _, _ = _recorder()
        recorder.run_cycle()
        FakeWatch.script = [[("BOOKMARK", {"metadata": {}}, "150"), ("MODIFIED", "junk", None)]]
        result = recorder.run_cycle()
        watch = FakeWatch.instances[-1]
        assert watch.kwargs["resource_version"] == "100"
        assert watch.kwargs["label_selector"] == ptr.JOB_POD_LABEL
        assert watch.kwargs["allow_watch_bookmarks"] is True
        assert watch.kwargs["timeout_seconds"] == ptr.WATCH_TIMEOUT_SECONDS
        assert result.events == 0
        assert recorder._resource_version == "150"

    def test_410_gone_lists_again(self, caplog: pytest.LogCaptureFixture) -> None:
        core = FakeCore([_page([]), _page([], rv="300")])
        recorder, core, _, _ = _recorder(core)
        recorder.run_cycle()
        FakeWatch.script = [ApiException(status=410, reason="Gone")]
        with caplog.at_level(logging.WARNING):
            assert recorder.run_cycle().errors == []
        assert recorder._resource_version is None
        assert "410 Gone" in caplog.text
        recorder.run_cycle()
        assert recorder._resource_version == "300"

    def test_another_api_error_backs_off(self) -> None:
        recorder, _, _, _ = _recorder()
        recorder.run_cycle()
        FakeWatch.script = [ApiException(status=500, reason="Internal")]
        result = recorder.run_cycle()
        assert result.errors and recorder._failures == 1
        assert recorder.run_cycle().errors == []
        assert recorder._failures == 0

    def test_a_batch_stops_at_the_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ptr, "WATCH_BATCH_LIMIT", 2)
        recorder, _, batch, _ = _recorder()
        batch.add()
        recorder.run_cycle()
        FakeWatch.script = [[("MODIFIED", _pod(f"trial-1-{i}"), str(101 + i)) for i in range(3)]]
        result = recorder.run_cycle()
        assert result.events == 2
        assert recorder._resource_version == "102"

    def test_a_stop_mid_batch_ends_it(self) -> None:
        recorder, _, batch, _ = _recorder()
        batch.add()
        recorder.run_cycle()
        observe = recorder._observe

        def observe_then_stop(*args: Any) -> None:
            observe(*args)
            recorder._stop.set()

        recorder._observe = observe_then_stop  # type: ignore[method-assign]
        FakeWatch.script = [
            [("MODIFIED", _pod("trial-1-a"), "101"), ("MODIFIED", _pod("trial-1-b"), "102")]
        ]
        result = recorder.run_cycle()
        assert result.events == 1
        assert recorder._resource_version == "101"

    def test_a_busy_watch_ends_once_a_record_is_due(self) -> None:
        recorder, _, batch, clock = _recorder(FakeCore([_page([_pod("trial-1-a")])]))
        batch.add()
        recorder.run_cycle()
        assert recorder._pending
        _later(clock)
        FakeWatch.script = [
            [("MODIFIED", _pod("trial-1-b"), "101"), ("MODIFIED", _pod("trial-1-c"), "102")]
        ]
        result = recorder.run_cycle()
        # The first event finds the list's record due: the request ends there,
        # the write goes out, and the next request resumes after that event.
        assert FakeWatch.instances[-1].kwargs["timeout_seconds"] == 1
        assert result.events == 1
        assert result.written == ["gco-jobs/trial-1"]
        assert recorder._resource_version == "101"

    def test_a_stop_that_breaks_the_read_is_no_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        recorder, _, _, _ = _recorder()
        recorder.run_cycle()
        recorder._stop.set()
        # What stop() does to a read in flight: it shuts the socket down.
        FakeWatch.script = [ConnectionError("Connection broken: BrokenPipeError(32)")]
        with caplog.at_level(logging.WARNING):
            result = recorder.run_cycle()
        assert result.errors == [] and recorder._failures == 0
        assert recorder._resource_version == "100"
        assert "failed" not in caplog.text

    def test_a_list_reads_every_page(self) -> None:
        core = FakeCore(
            [_page([_pod("trial-1-a")], token="next"), _page([_pod("trial-1-b")], rv=None)]
        )
        recorder, core, batch, _ = _recorder(core)
        batch.add()
        result = recorder.run_cycle()
        assert result.listed == 2
        assert "_continue" not in core.list_calls[0]
        assert core.list_calls[1]["_continue"] == "next"
        assert recorder._resource_version == "100"

    def test_a_list_without_a_version_is_a_failure(self) -> None:
        recorder, _, _, _ = _recorder(FakeCore([_page([], rv=None)]))
        result = recorder.run_cycle()
        assert result.errors == ["RuntimeError: the pod list carried no resourceVersion"]
        assert recorder._resource_version is None

    def test_a_response_that_is_not_an_object_is_a_failure(self) -> None:
        recorder, _, _, _ = _recorder(FakeCore([["not", "an", "object"]]))  # type: ignore[list-item]
        assert recorder.run_cycle().errors[0].startswith("TypeError")

    def test_a_response_without_release_conn_is_read(self) -> None:
        response = types.SimpleNamespace(data=b'{"a": 1}')
        assert ptr._json_body(response) == {"a": 1}

    def test_the_node_cache_is_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ptr, "NODE_CACHE_SIZE", 1)
        core = FakeCore()
        core.nodes["n2"] = _node("n2")
        recorder, _, _, _ = _recorder(core)
        recorder.run_cycle()
        assert list(recorder._nodes) == ["n2"]
        recorder._node("n2")  # a hit keeps it
        assert list(recorder._nodes) == ["n2"]

    def test_backoff_doubles_up_to_its_cap(self) -> None:
        assert [ptr._backoff_seconds(n) for n in (1, 2, 3)] == [1.0, 2.0, 4.0]
        assert ptr._backoff_seconds(20) == ptr.RETRY_BACKOFF_MAX_SECONDS


# ── The thread ─────────────────────────────────────────────────────────


class TestThread:
    def test_run_waits_on_standby_backs_off_and_paces_a_quiet_watch(self) -> None:
        recorder, _, _, _ = _recorder()
        delays: list[float] = []
        results = [
            ptr.CycleResult(held=False),
            ptr.CycleResult(held=True, errors=["boom"]),
            ptr.CycleResult(held=True),
            ptr.CycleResult(held=True, listed=3),
        ]

        def cycle() -> ptr.CycleResult:
            result = results.pop(0)
            recorder._failures = 1 if result.errors else 0
            if not results:
                recorder._stop.set()
            return result

        def wait(delay: float) -> bool:
            delays.append(delay)
            return False

        recorder.run_cycle = cycle  # type: ignore[method-assign]
        recorder._stop.wait = wait  # type: ignore[method-assign]
        recorder._run()
        assert delays == [ptr.STANDBY_POLL_SECONDS, ptr.RETRY_BACKOFF_INITIAL_SECONDS, 1.0]

    def test_start_stop_writes_what_waited_and_releases_the_lease(self) -> None:
        elector = FakeElector()
        recorder, _, batch, _ = _recorder(FakeCore([_page([_pod()])]), elector=elector)
        batch.add()
        recorder.start()
        try:
            for _ in range(200):
                if recorder._resource_version is not None:
                    break
                recorder._stop.wait(0.01)
            recorder.start()  # already running: no second thread
        finally:
            recorder.stop(timeout=5.0)
        assert recorder._thread is not None and not recorder._thread.is_alive()
        assert batch.records()[0][0]["name"] == "trial-1-abcde"
        assert elector.released == 1
        assert not recorder._leader

    def test_stop_ends_a_watch_in_flight(self) -> None:
        recorder, _, _, _ = _recorder()
        watch = FakeWatch()
        recorder._watch = watch  # type: ignore[assignment]
        recorder.stop(timeout=0.1)
        assert watch.stopped
        assert recorder._stop.is_set()

    def test_stop_without_a_hold_releases_nothing(self) -> None:
        elector = FakeElector()
        recorder, _, _, _ = _recorder(elector=elector)
        recorder.stop()
        assert elector.released == 0


# ── Health monitor wiring ──────────────────────────────────────────────


class TestHealthMonitorWiring:
    @staticmethod
    def _monitor(env: dict[str, str]) -> Any:
        from kubernetes import config as k8s_config

        from gco.models import ResourceThresholds
        from gco.services.health_monitor import HealthMonitor

        with (
            patch("gco.services.health_monitor.config") as mock_config,
            patch("gco.services.health_monitor.client"),
            patch.dict("os.environ", env, clear=True),
        ):
            mock_config.ConfigException = k8s_config.ConfigException
            mock_config.load_incluster_config.return_value = None
            return HealthMonitor(
                "c1", "us-east-1", ResourceThresholds(80, 80, 60), job_namespaces={"gco-jobs"}
            )

    def test_the_recorder_uses_its_own_lease(self) -> None:
        monitor = self._monitor(
            {
                "POD_NAME": "health-monitor-0",
                "POD_NAMESPACE": "gco-system",
                "POD_TERMINATIONS_LEASE_NAME": "gco-health-monitor-pod-terminations",
                "POD_TERMINATIONS_LEASE_DURATION": "120",
            }
        )
        recorder = monitor.pod_termination_recorder
        identity = recorder.elector.identity
        assert (identity.name, identity.namespace, identity.holder, identity.duration_seconds) == (
            "gco-health-monitor-pod-terminations",
            "gco-system",
            "health-monitor-0",
            120,
        )
        assert recorder.elector.label == "pod-terminations"
        assert recorder.job_namespaces == frozenset({"gco-jobs"})
        assert recorder.core_v1 is monitor.core_v1 and recorder.batch_v1 is monitor.batch_v1

    def test_the_defaults_without_an_environment(self) -> None:
        recorder = self._monitor({}).pod_termination_recorder
        assert recorder.elector.identity.name == "gco-health-monitor-pod-terminations"
        assert recorder.elector.identity.duration_seconds == 60

    def test_the_lifespan_starts_and_stops_the_recorder(self) -> None:
        from fastapi.testclient import TestClient

        import gco.services.health_api as health_api

        monitor = MagicMock(cluster_id="c1", region="us-east-1")
        with (
            patch.object(health_api, "create_health_monitor_from_env", return_value=monitor),
            patch.object(health_api, "HealthMonitorMetrics"),
            patch.object(health_api, "create_webhook_dispatcher_from_env"),
            TestClient(health_api.app),
        ):
            monitor.pod_termination_recorder.start.assert_called_once_with()
            monitor.pod_termination_recorder.stop.assert_not_called()
        monitor.pod_termination_recorder.stop.assert_called_once_with()
