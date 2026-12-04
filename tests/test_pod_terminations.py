"""The pod termination record format (`gco/pod_terminations.py`): which pod
endings are recorded (Failed, deleted or disrupted before success, a container
restart; never a clean success or a pod still running), what a record keeps
(phase, node with its EC2 instance ID from the provider ID or the node name,
instance type, capacity type including HyperPod, zone, each container's reason,
exit code, signal, start, finish, restart count and last termination, the
`DisruptionTarget` condition, bounded messages) and when it ended; the Job
owner; merging by pod UID (a record that adds no fact leaves the stored one
as it was, `observed_at` included), the cap by count and by bytes with the pods that
ended first dropped; the stored annotation with the Job's UID, ignored when
copied to another Job or malformed; and the served form with every field
present and type-checked.

The recorder writes these records into a Job's ``gco.aws/pod-terminations``
annotation and the jobs API serves them as ``pod_terminations``, so these
tests pin both halves of that contract with plain JSON objects as the API
server returns them.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from gco import pod_terminations as pt

OBSERVED = datetime(2026, 1, 15, 14, 5, 0, tzinfo=UTC)
INSTANCE = "i-0123456789abcdef0"
NODE = pt.NodeFacts(
    name=INSTANCE,
    instance_id=INSTANCE,
    instance_type="g6e.xlarge",
    capacity_type="spot",
    zone="us-east-1b",
)


def _terminated(
    reason: str = "OOMKilled",
    exit_code: int = 137,
    *,
    started: str = "2026-01-15T10:20:01Z",
    finished: str = "2026-01-15T10:24:12Z",
    signal: Any = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "reason": reason,
        "exitCode": exit_code,
        "startedAt": started,
        "finishedAt": finished,
        "containerID": "containerd://abc",
    }
    if signal is not None:
        state["signal"] = signal
    return state


def _container(
    name: str = "main",
    *,
    state: dict[str, Any] | None = None,
    restarts: int = 0,
    last: dict[str, Any] | None = None,
) -> dict[str, Any]:
    status: dict[str, Any] = {
        "name": name,
        "ready": False,
        "restartCount": restarts,
        "image": "trainer:1",
        "state": state if state is not None else {"terminated": _terminated()},
        "lastState": {"terminated": last} if last is not None else {},
    }
    return status


def _pod(
    *,
    name: str = "trial-1-abcde",
    uid: str = "pod-uid-1",
    phase: str | None = "Failed",
    node: str | None = INSTANCE,
    containers: list[dict[str, Any]] | None = None,
    init_containers: list[dict[str, Any]] | None = None,
    deletion: str | None = None,
    conditions: list[dict[str, Any]] | None = None,
    reason: str | None = None,
    message: str | None = None,
    owners: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "name": name,
        "namespace": "gco-jobs",
        "uid": uid,
        "ownerReferences": owners
        if owners is not None
        else [{"apiVersion": "batch/v1", "kind": "Job", "name": "trial-1", "uid": "job-uid-1"}],
    }
    if deletion is not None:
        metadata["deletionTimestamp"] = deletion
    status: dict[str, Any] = {
        "startTime": "2026-01-15T10:19:58Z",
        "containerStatuses": containers if containers is not None else [_container()],
        "conditions": conditions or [],
    }
    if phase is not None:
        status["phase"] = phase
    if init_containers is not None:
        status["initContainerStatuses"] = init_containers
    if reason is not None:
        status["reason"] = reason
    if message is not None:
        status["message"] = message
    spec: dict[str, Any] = {}
    if node is not None:
        spec["nodeName"] = node
    return {"metadata": metadata, "spec": spec, "status": status}


def _disruption(status: str = "True", reason: str = "EvictionByEvictionAPI") -> dict[str, Any]:
    return {
        "type": "DisruptionTarget",
        "status": status,
        "reason": reason,
        "message": "Eviction API: evicting",
        "lastTransitionTime": "2026-01-15T11:02:10Z",
    }


def _record(pod: dict[str, Any], *, node: pt.NodeFacts | None = NODE, deleted: bool = False):
    return pt.termination_record(pod, node=node, deleted=deleted, observed_at=OBSERVED)


class TestInstanceId:
    @pytest.mark.parametrize(
        ("candidates", "expected"),
        [
            (("aws:///us-east-1a/i-0123456789abcdef0",), INSTANCE),
            (("aws:///us-east-1a/i-01234567",), "i-01234567"),
            ((None, "i-0123456789abcdef0"), INSTANCE),
            (("aws:///use1-az2/sagemaker/cluster/hyperpod-x1-i-0123456789abcdef0",), INSTANCE),
            (("hyperpod-i-0123456789abcdef0",), INSTANCE),
            (("ip-10-0-1-7.us-east-1.compute.internal",), None),
            (("aws:///us-east-1a/i-0123",), None),
            ((42, ["i-0123456789abcdef0"]), None),
            ((), None),
        ],
    )
    def test_the_first_candidate_naming_an_instance_wins(self, candidates, expected) -> None:
        assert pt.instance_id(*candidates) == expected


class TestNodeFacts:
    def test_a_karpenter_node(self) -> None:
        node = {
            "metadata": {
                "name": "ip-10-0-1-7.us-east-1.compute.internal",
                "labels": {
                    pt.INSTANCE_TYPE_LABEL: "g6e.xlarge",
                    pt.CAPACITY_TYPE_LABEL: "spot",
                    pt.ZONE_LABEL: "us-east-1b",
                    "bad": 3,
                },
            },
            "spec": {"providerID": "aws:///us-east-1b/i-0123456789abcdef0"},
        }
        assert pt.node_facts(node) == pt.NodeFacts(
            name="ip-10-0-1-7.us-east-1.compute.internal",
            instance_id=INSTANCE,
            instance_type="g6e.xlarge",
            capacity_type="spot",
            zone="us-east-1b",
        )

    def test_a_hyperpod_node_reports_hyperpod_capacity(self) -> None:
        node = {
            "metadata": {
                "name": "hyperpod-i-0123456789abcdef0",
                "labels": {pt.CAPACITY_PROVIDER_LABEL: pt.CAPACITY_PROVIDER_HYPERPOD},
            }
        }
        facts = pt.node_facts(node)
        assert facts is not None
        assert facts.capacity_type == "hyperpod"
        assert facts.instance_id == INSTANCE
        assert facts.instance_type is None and facts.zone is None

    def test_a_node_without_capacity_labels(self) -> None:
        facts = pt.node_facts({"metadata": {"name": "n1", "labels": None}, "spec": None})
        assert facts == pt.NodeFacts(name="n1")

    @pytest.mark.parametrize("node", [{}, {"metadata": {"name": ""}}, {"metadata": "x"}])
    def test_a_node_without_a_name_is_none(self, node) -> None:
        assert pt.node_facts(node) is None

    def test_an_unknown_node_keeps_what_its_name_says(self) -> None:
        assert pt.unknown_node(INSTANCE) == pt.NodeFacts(name=INSTANCE, instance_id=INSTANCE)
        assert pt.unknown_node("ip-10-0-1-7") == pt.NodeFacts(name="ip-10-0-1-7")


class TestJobOwner:
    def test_the_job_owner(self) -> None:
        assert pt.job_owner(_pod()) == ("trial-1", "job-uid-1")

    @pytest.mark.parametrize(
        "owners",
        [
            [],
            ["not a mapping"],
            [{"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": "rs", "uid": "u"}],
            [{"apiVersion": "batch/v1beta1", "kind": "Job", "name": "j", "uid": "u"}],
            [{"apiVersion": "batch/v1", "kind": "Job", "name": "", "uid": "u"}],
            [{"apiVersion": "batch/v1", "kind": "Job", "name": "j"}],
        ],
    )
    def test_no_job_owner(self, owners) -> None:
        assert pt.job_owner(_pod(owners=owners)) is None

    def test_the_first_job_owner_after_others(self) -> None:
        owners = [
            {"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": "rs", "uid": "u"},
            {"apiVersion": "batch/v1", "kind": "Job", "name": "j", "uid": "u2"},
        ]
        assert pt.job_owner(_pod(owners=owners)) == ("j", "u2")

    def test_a_pod_without_metadata(self) -> None:
        assert pt.job_owner({}) is None


class TestWhatIsRecorded:
    def test_an_oom_killed_pod(self) -> None:
        record = _record(_pod())
        assert record == {
            "name": "trial-1-abcde",
            "uid": "pod-uid-1",
            "phase": "Failed",
            "node": INSTANCE,
            "instance_id": INSTANCE,
            "instance_type": "g6e.xlarge",
            "capacity_type": "spot",
            "zone": "us-east-1b",
            "start_time": "2026-01-15T10:19:58Z",
            "ended_at": "2026-01-15T10:24:12Z",
            "containers": [
                {
                    "name": "main",
                    "restartCount": 0,
                    "state": "terminated",
                    "reason": "OOMKilled",
                    "exitCode": 137,
                    "startedAt": "2026-01-15T10:20:01Z",
                    "finishedAt": "2026-01-15T10:24:12Z",
                }
            ],
            "observed_at": "2026-01-15T14:05:00Z",
        }

    def test_a_drain_for_a_spot_reclaim(self) -> None:
        """Eviction under way: the containers still run, the condition names the drain."""
        pod = _pod(
            phase="Running",
            containers=[_container(state={"running": {"startedAt": "2026-01-15T10:20:01Z"}})],
            deletion="2026-01-15T11:02:10Z",
            conditions=[_disruption(), {"type": "Ready", "status": "True"}, "junk"],
        )
        record = _record(pod)
        assert record is not None
        assert record["disruption_target"] == {
            "reason": "EvictionByEvictionAPI",
            "message": "Eviction API: evicting",
            "since": "2026-01-15T11:02:10Z",
        }
        assert record["deleted_at"] == "2026-01-15T11:02:10Z"
        assert record["containers"] == [
            {
                "name": "main",
                "restartCount": 0,
                "state": "running",
                "startedAt": "2026-01-15T10:20:01Z",
            }
        ]
        assert record["ended_at"] == "2026-01-15T11:02:10Z"

    def test_a_disruption_that_is_not_true_is_ignored(self) -> None:
        pod = _pod(
            phase="Running",
            containers=[_container(state={"running": {}})],
            conditions=[_disruption(status="False")],
        )
        assert _record(pod) is None

    def test_a_deleted_pod_with_no_finish_ends_at_its_deletion_timestamp(self) -> None:
        pod = _pod(
            phase="Pending",
            node=None,
            containers=[_container(state={"waiting": {"reason": "ContainerCreating"}})],
            deletion="2026-01-15T11:00:00Z",
        )
        record = _record(pod, node=None)
        assert record is not None
        assert record["ended_at"] == "2026-01-15T11:00:00Z"
        assert "node" not in record and "instance_id" not in record
        assert record["containers"][0] == {
            "name": "main",
            "restartCount": 0,
            "state": "waiting",
            "reason": "ContainerCreating",
        }

    def test_a_deleted_event_with_nothing_else_ends_when_observed(self) -> None:
        pod = _pod(phase="Running", containers=[_container(state={})])
        record = _record(pod, deleted=True)
        assert record is not None
        assert record["ended_at"] == "2026-01-15T14:05:00Z"
        # No deletionTimestamp on the object: the deletion is dated when it was seen.
        assert record["deleted_at"] == "2026-01-15T14:05:00Z"
        assert record["containers"] == [{"name": "main", "restartCount": 0}]

    def test_a_running_pod_is_not_recorded(self) -> None:
        pod = _pod(phase="Running", containers=[_container(state={"running": {}})])
        assert _record(pod) is None

    def test_a_clean_success_is_not_recorded(self) -> None:
        pod = _pod(
            phase="Succeeded",
            containers=[_container(state={"terminated": _terminated("Completed", 0)})],
        )
        assert _record(pod) is None
        # Not even when the garbage collector deletes it later.
        assert _record(dict(pod, metadata={**pod["metadata"], "deletionTimestamp": "x"})) is None

    def test_a_success_after_an_in_place_restart_is_recorded(self) -> None:
        container = _container(
            state={"terminated": _terminated("Completed", 0)},
            restarts=2,
            last=_terminated("OOMKilled", 137, signal=9),
        )
        record = _record(_pod(phase="Succeeded", containers=[container]))
        assert record is not None
        assert record["containers"][0]["restartCount"] == 2
        assert record["containers"][0]["lastState"] == {
            "reason": "OOMKilled",
            "exitCode": 137,
            "signal": 9,
            "startedAt": "2026-01-15T10:20:01Z",
            "finishedAt": "2026-01-15T10:24:12Z",
        }

    def test_a_success_under_a_disruption_is_recorded(self) -> None:
        pod = _pod(
            phase="Succeeded",
            containers=[_container(state={"terminated": _terminated("Completed", 0)})],
            conditions=[_disruption(reason="TerminationByKubelet")],
        )
        record = _record(pod)
        assert record is not None
        assert record["disruption_target"]["reason"] == "TerminationByKubelet"

    def test_init_containers_and_the_latest_finish(self) -> None:
        init = _container(
            "setup", state={"terminated": _terminated("Error", 1, finished="2026-01-15T10:25:00Z")}
        )
        pod = _pod(init_containers=[init, "junk"], containers=[_container(), 7])
        record = _record(pod)
        assert record is not None
        assert record["init_containers"][0]["reason"] == "Error"
        assert len(record["containers"]) == 1
        assert record["ended_at"] == "2026-01-15T10:25:00Z"

    def test_the_pod_level_reason_and_long_messages_are_bounded(self) -> None:
        pod = _pod(reason="Evicted", message="m" * 2000)
        record = _record(pod)
        assert record is not None
        assert record["reason"] == "Evicted"
        assert record["message"] == "m" * pt.MAX_MESSAGE_CHARS

    def test_odd_values_are_left_out(self) -> None:
        state = {
            "terminated": {
                "reason": "",
                "exitCode": True,
                "signal": "9",
                "startedAt": "not a time",
                "finishedAt": None,
            }
        }
        record = _record(_pod(containers=[_container(state=state, restarts="1")]))
        assert record is not None
        assert record["containers"] == [{"name": "main", "state": "terminated"}]
        assert record["ended_at"] == "2026-01-15T14:05:00Z"

    def test_node_facts_of_another_node_are_not_used(self) -> None:
        record = _record(_pod(node="ip-10-0-1-7"), node=NODE)
        assert record is not None
        assert record["node"] == "ip-10-0-1-7"
        assert "instance_type" not in record and "instance_id" not in record

    def test_a_node_without_facts_names_its_instance(self) -> None:
        record = _record(_pod(), node=None)
        assert record is not None
        assert record["instance_id"] == INSTANCE
        assert "instance_type" not in record

    @pytest.mark.parametrize("field", ["name", "uid"])
    def test_a_pod_without_identity_is_not_recorded(self, field) -> None:
        pod = _pod()
        pod["metadata"][field] = ""
        assert _record(pod) is None

    def test_a_pod_without_status_or_spec(self) -> None:
        record = pt.termination_record(
            {"metadata": {"name": "p", "uid": "u"}}, node=None, deleted=True, observed_at=OBSERVED
        )
        assert record == {
            "name": "p",
            "uid": "u",
            "ended_at": "2026-01-15T14:05:00Z",
            "deleted_at": "2026-01-15T14:05:00Z",
            "observed_at": "2026-01-15T14:05:00Z",
        }


class TestFingerprint:
    def test_equal_facts_observed_apart_are_equal(self) -> None:
        first = _record(_pod())
        later = pt.termination_record(
            _pod(), node=NODE, deleted=False, observed_at=datetime(2026, 1, 16, tzinfo=UTC)
        )
        assert first is not None and later is not None
        assert first != later
        assert pt.fingerprint(first) == pt.fingerprint(later)

    def test_different_facts_differ(self) -> None:
        first = _record(_pod())
        other = _record(_pod(deletion="2026-01-15T11:00:00Z"))
        assert first is not None and other is not None
        assert pt.fingerprint(first) != pt.fingerprint(other)


def _stored(uid: str, ended: str, **fields: Any) -> dict[str, Any]:
    return {"name": f"pod-{uid}", "uid": uid, "phase": "Failed", "ended_at": ended, **fields}


class TestMerge:
    def test_a_later_record_of_a_pod_keeps_what_it_does_not_know(self) -> None:
        existing = [_stored("a", "2026-01-15T11:00:00Z", instance_type="g6e.xlarge")]
        incoming = [_stored("a", "2026-01-15T11:00:05Z", phase="Failed", deleted_at="x")]
        merged, dropped = pt.merge_records(existing, incoming, job_uid="j")
        assert merged == [
            {
                "name": "pod-a",
                "uid": "a",
                "phase": "Failed",
                "ended_at": "2026-01-15T11:00:05Z",
                "instance_type": "g6e.xlarge",
                "deleted_at": "x",
            }
        ]
        assert dropped == []

    def test_a_record_that_adds_no_fact_keeps_when_it_was_first_seen(self) -> None:
        existing = [_stored("a", "2026-01-15T11:00:00Z", observed_at="2026-01-15T11:00:03Z")]
        again = [_stored("a", "2026-01-15T11:00:00Z", observed_at="2026-01-15T14:05:00Z")]
        merged, dropped = pt.merge_records(existing, again, job_uid="j")
        assert merged == existing
        assert dropped == []

    def test_records_are_ordered_by_when_they_ended(self) -> None:
        merged, _ = pt.merge_records(
            [_stored("b", "2026-01-15T12:00:00Z")],
            [_stored("a", "2026-01-15T11:00:00Z"), _stored("c", "garbage")],
            job_uid="j",
        )
        assert [record["uid"] for record in merged] == ["c", "a", "b"]

    def test_past_the_cap_the_pods_that_ended_first_go(self) -> None:
        existing = [_stored(str(i), f"2026-01-15T11:00:{i:02d}Z") for i in range(5)]
        merged, dropped = pt.merge_records(
            existing, [_stored("9", "2026-01-15T11:01:00Z")], job_uid="j", max_records=4
        )
        assert [record["uid"] for record in merged] == ["2", "3", "4", "9"]
        assert dropped == ["0", "1"]

    def test_past_the_byte_budget_the_pods_that_ended_first_go(self) -> None:
        big = [_stored(str(i), f"2026-01-15T11:00:{i:02d}Z", message="m" * 400) for i in range(4)]
        merged, dropped = pt.merge_records(big, [], job_uid="j", max_bytes=1100)
        assert len(pt.dump_records("j", merged, 0)) <= 1100
        assert dropped == [str(i) for i in range(4 - len(merged))]
        assert merged and dropped

    def test_a_budget_nothing_fits_in_drops_everything(self) -> None:
        merged, dropped = pt.merge_records([_stored("a", "t")], [], job_uid="j", max_bytes=10)
        assert merged == [] and dropped == ["a"]


class TestStoredForm:
    def test_round_trip(self) -> None:
        records = [_stored("a", "2026-01-15T11:00:00Z")]
        annotations = {pt.POD_TERMINATIONS_ANNOTATION: pt.dump_records("job-uid", records, 3)}
        assert pt.load_records(annotations, job_uid="job-uid") == (records, 3)
        assert json.loads(annotations[pt.POD_TERMINATIONS_ANNOTATION])["job_uid"] == "job-uid"

    def test_records_copied_from_another_job_are_ignored(self) -> None:
        annotations = {
            pt.POD_TERMINATIONS_ANNOTATION: pt.dump_records("other", [_stored("a", "t")], 0)
        }
        assert pt.load_records(annotations, job_uid="job-uid") == ([], 0)

    @pytest.mark.parametrize(
        "annotations",
        [
            None,
            {},
            ["not a mapping"],
            {pt.POD_TERMINATIONS_ANNOTATION: 7},
            {pt.POD_TERMINATIONS_ANNOTATION: "not json"},
            {pt.POD_TERMINATIONS_ANNOTATION: "[1, 2]"},
        ],
    )
    def test_nothing_readable(self, annotations) -> None:
        assert pt.load_records(annotations, job_uid="job-uid") == ([], 0)

    def test_without_the_jobs_uid_nothing_is_trusted(self) -> None:
        annotations = {pt.POD_TERMINATIONS_ANNOTATION: pt.dump_records("u", [_stored("a", "t")], 0)}
        assert pt.load_records(annotations, job_uid=None) == ([], 0)

    def test_malformed_entries_and_counts_are_skipped(self) -> None:
        value = json.dumps(
            {
                "job_uid": "u",
                "pods": [_stored("a", "t"), {"uid": 1, "name": "x"}, {"uid": "b"}, "junk"],
                "omitted": -2,
            }
        )
        assert pt.load_records({pt.POD_TERMINATIONS_ANNOTATION: value}, job_uid="u") == (
            [_stored("a", "t")],
            0,
        )
        for pods in ("not a list", None):
            value = json.dumps({"job_uid": "u", "pods": pods, "omitted": "3"})
            assert pt.load_records({pt.POD_TERMINATIONS_ANNOTATION: value}, job_uid="u") == ([], 0)

    def test_the_annotation_is_kept_out_of_the_reported_annotations(self) -> None:
        annotations = {"team": "ml", pt.POD_TERMINATIONS_ANNOTATION: "{}"}
        assert pt.without_records(annotations) == {"team": "ml"}
        assert pt.without_records(None) == {}
        assert pt.without_records(["junk"]) == {}


class TestServedForm:
    def test_every_field_is_present(self) -> None:
        record = _record(_pod(conditions=[_disruption()], reason="Evicted"))
        assert record is not None
        annotations = {pt.POD_TERMINATIONS_ANNOTATION: pt.dump_records("job-uid-1", [record], 2)}
        summary = pt.pod_terminations_summary(annotations, job_uid="job-uid-1")
        assert summary is not None
        assert summary["omitted"] == 2
        (served,) = summary["pods"]
        assert list(served) == list(pt.RECORD_FIELDS)
        assert served["deleted_at"] is None
        assert served["init_containers"] == []
        assert served["disruption_target"]["reason"] == "EvictionByEvictionAPI"
        (container,) = served["containers"]
        assert list(container) == list(pt.CONTAINER_FIELDS)
        assert container["reason"] == "OOMKilled" and container["exitCode"] == 137
        assert container["lastState"] is None and container["signal"] is None

    def test_odd_stored_values_are_served_as_null(self) -> None:
        stored = {
            "name": "p",
            "uid": "u",
            "phase": 5,
            "disruption_target": "x",
            "containers": [
                {"name": "c", "state": "exploded", "exitCode": "1", "lastState": {"exitCode": 9}},
                "junk",
            ],
            "init_containers": "nope",
        }
        served = pt.served_record(stored)
        assert served["phase"] is None
        assert served["disruption_target"] is None
        assert served["init_containers"] == []
        (container,) = served["containers"]
        assert container["state"] is None and container["exitCode"] is None
        assert container["lastState"] == {
            "reason": None,
            "exitCode": 9,
            "signal": None,
            "startedAt": None,
            "finishedAt": None,
        }

    def test_a_job_without_records_reports_none(self) -> None:
        assert pt.pod_terminations_summary(None, job_uid="u") is None
        assert pt.pod_terminations_summary({"x": "y"}, job_uid="u") is None

    def test_omitted_records_alone_are_still_reported(self) -> None:
        annotations = {pt.POD_TERMINATIONS_ANNOTATION: pt.dump_records("u", [], 4)}
        assert pt.pod_terminations_summary(annotations, job_uid="u") == {"pods": [], "omitted": 4}
