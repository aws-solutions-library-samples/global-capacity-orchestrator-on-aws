"""The live harness's ``pod-terminations`` action and its probe
(``checks/pod_terminations.py``) against a scripted GCO API, a fake kubectl and
a fake clock: the OOM Job fails, Get Job records its pod as `OOMKilled` with
exit code 137 on the instance the pods route placed it on, the probe deletes
the pod with its UID as a precondition, and once Get Job Pods lists it no more
both routes report the same record with the deletion; the evicted Job's pod is
found running, evicted through the Eviction API with its UID, and its record
carries `EvictionByEvictionAPI` and exit code 143; then both Jobs are deleted.
Each broken promise fails by name (a Job that succeeded, a record that never
comes, another exit code or reason, wrong node facts, a record lost or changed
once the pod is gone, the routes disagreeing, a read error, a pod gone before
its eviction, a refused kubectl call, a Job gone mid-poll) with the Jobs left
for teardown. Also a Job an earlier attempt left being replaced, an OOM pod
that was gone before the probe looked, the action's session and checkpoint,
and both smoke manifests passing the shipped admission policy.

The probe submits two Jobs through the shared API submission, has one pod
killed at its memory limit and deleted and the other evicted, and then holds
the deployment to ``docs/API.md``: Get Job and Get Job Pods keep reporting how
each pod ended after the pod is gone. These tests drive it with a scripted
API, a fake kubectl and a fake clock.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from gco.job_admission import JobValidationPolicy, admit_manifest
from scripts.live_release_validation.actions import pod_terminations as action
from scripts.live_release_validation.checks import jobs as checks_jobs
from scripts.live_release_validation.checks import pod_terminations as probe
from scripts.live_release_validation.checks.cluster import KubectlError
from tests._live_validation_patching import patch_live_validation_helper

ROOT = Path(__file__).resolve().parents[1]
MANIFESTS = ROOT / "scripts" / "live_release_validation" / "manifests"
NODE = "i-0123456789abcdef0"
OOM, EVICT = probe.OOM_PATH, probe.EVICT_PATH
NOT_FOUND = 'Error from server (NotFound): pods "x" not found'


class FakeClock:
    """``time.monotonic`` and ``time.sleep`` for the probe: sleeping advances the clock."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(
        deployment_regions=("us-east-1", "us-west-2"),
        settings=SimpleNamespace(
            run_id="run-123", poll_interval_seconds=10, job_timeout_seconds=600
        ),
        checkpoint=SimpleNamespace(state={}),
        persist=MagicMock(),
        job_manager=SimpleNamespace(
            load_manifests=lambda path: list(
                yaml.safe_load_all(Path(path).read_text(encoding="utf-8"))
            )
        ),
    )


def _pod(
    name: str,
    path: str,
    *,
    phase: str = "Failed",
    state: str = "terminated",
    reason: str | None = "OOMKilled",
    exit_code: int | None = 137,
    node: str = NODE,
    labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A pod as Get Job Pods lists it."""
    return {
        "metadata": {
            "name": name,
            "uid": f"pod-{name}",
            "labels": {"batch.kubernetes.io/controller-uid": f"uid-{path}"},
        },
        "spec": {"nodeName": node},
        "status": {
            "phase": phase,
            "containerStatuses": [
                "junk",
                {"name": "other", "state": "running"},
                {"name": "smoke", "state": state, "reason": reason, "exitCode": exit_code},
            ],
        },
        "node": {
            "name": node,
            "instance_type": "m7g.large",
            "capacity_type": "spot",
            "labels": {"topology.kubernetes.io/zone": "us-east-1b"} if labels is None else labels,
        },
    }


def _record(
    name: str,
    *,
    state: str = "terminated",
    reason: str = "OOMKilled",
    exit_code: int = 137,
    deleted: bool = False,
    disruption: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """A pod termination record as Get Job serves it."""
    entry: dict[str, Any] = {
        "name": name,
        "uid": f"pod-{name}",
        "phase": "Failed",
        "node": NODE,
        "instance_id": NODE,
        "instance_type": "m7g.large",
        "capacity_type": "spot",
        "zone": "us-east-1b",
        "ended_at": "2026-01-15T10:04:12Z",
        "deleted_at": "2026-01-15T10:05:00Z" if deleted else None,
        "disruption_target": (
            {"reason": disruption, "message": "Eviction API: evicting"} if disruption else None
        ),
        "containers": [{"name": "smoke", "state": state, "reason": reason, "exitCode": exit_code}],
    }
    entry.update(fields)
    return entry


def _block(*records: dict[str, Any]) -> dict[str, Any]:
    return {"pods": ["junk", *records], "omitted": 0}


def _next(queue: list[Any]) -> Any:
    """The next scripted answer; the last one repeats."""
    return queue.pop(0) if len(queue) > 1 else queue[0]


class Cluster:
    """The GCO API and the cluster one probe run talks to, scripted per Job path.

    ``pod_lists`` and ``blocks`` are queues of what Get Job Pods lists and of
    the ``pod_terminations`` block Get Job reports, one entry per read (the
    last repeats), so the recorder's writes arrive a read or two late.
    Deleting or evicting a pod through the fake kubectl rewrites both.
    """

    def __init__(self) -> None:
        self.pod_lists: dict[str, list[list[dict[str, Any]]]] = {
            OOM: [[_pod("oom-a", OOM)]],
            EVICT: [
                [_pod("evict-a", EVICT, phase="Pending", state="waiting", reason=None)],
                [_pod("evict-a", EVICT, phase="Running", state="waiting", reason=None)],
                [
                    _pod(
                        "evict-a",
                        EVICT,
                        phase="Running",
                        state="running",
                        reason=None,
                        exit_code=None,
                    )
                ],
            ],
        }
        self.blocks: dict[str, list[Any]] = {
            OOM: [None, _block(_record("oom-a", state="running")), _block(_record("oom-a"))],
            EVICT: [None],
        }
        self.after_delete: list[Any] = [
            _block(_record("oom-a")),
            _block(_record("oom-a", deleted=True)),
        ]
        self.after_evict: list[Any] = [
            _block(_record("evict-a", state="running", disruption="EvictionByEvictionAPI")),
            _block(
                _record(
                    "evict-a",
                    reason="Error",
                    exit_code=143,
                    deleted=True,
                    disruption="EvictionByEvictionAPI",
                )
            ),
        ]
        self.status = "failed"
        self.previous: dict[str, dict[str, Any]] = {}
        self.missing: set[str] = set()
        # Get Job reads left before the Job is gone; None: it stays.
        self.job_reads_left: int | None = None
        self.pods_error: str | None = None
        self.pods_block: dict[str, Any] | None = None
        self.last_block: dict[str, Any] = {}
        self.deleted: list[str] = []
        self.submitted: list[str] = []

    # The patched checks/jobs.py helpers.

    def register(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        return self.previous.get(kwargs["path"], {"name": kwargs["name"], "uid": None})

    def submit(self, ctx: Any, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        path = kwargs["path"]
        self.submitted.append(kwargs["manifest_filename"])
        record = {
            "name": f"gco-live-{path}-run-123",
            "namespace": "gco-jobs",
            "region": "us-east-1",
            "path": path,
            "uid": f"uid-{path}",
        }
        return record, {"submitted": True}

    def terminal(self, ctx: Any, record: dict[str, Any]) -> tuple[dict[str, Any], list[Any]]:
        condition = "Failed" if self.status == "failed" else "Complete"
        return {"status": {"conditions": [{"type": condition, "status": "True"}]}}, []

    def get_job(self, ctx: Any, record: dict[str, Any]) -> dict[str, Any] | None:
        path = record["path"]
        if path in self.missing or self.job_reads_left == 0:
            return None
        if self.job_reads_left is not None:
            self.job_reads_left -= 1
        block = _next(self.blocks[path])
        self.last_block[path] = block
        return {"metadata": {"name": record["name"]}, "pod_terminations": block}

    def read_pods(self, ctx: Any, record: dict[str, Any]) -> dict[str, Any]:
        path = record["path"]
        block = self.pods_block if self.pods_block is not None else self.last_block.get(path)
        return {
            "job_name": record["name"],
            "pods": ["junk", _pod("someone-else", "other-job"), *_next(self.pod_lists[path])],
            "pod_terminations": block,
            "pod_terminations_error": self.pods_error,
        }

    def delete_job(self, ctx: Any, record: dict[str, Any]) -> dict[str, Any]:
        self.deleted.append(record["name"])
        return {"deleted": record["name"]}

    # What the fake kubectl does to the cluster.

    def on_delete(self, pod: str, uid: str) -> None:
        assert (pod, uid) == ("oom-a", "pod-oom-a")
        self.pod_lists[OOM] = [[_pod("oom-a", OOM)], []]
        self.blocks[OOM] = list(self.after_delete)

    def on_evict(self, pod: str, uid: str) -> None:
        assert (pod, uid) == ("evict-a", "pod-evict-a")
        replacement = _pod("evict-b", EVICT, phase="Running", state="running", reason=None)
        self.pod_lists[EVICT] = [[self.pod_lists[EVICT][-1][0]], [replacement]]
        self.blocks[EVICT] = list(self.after_evict)

    def run(self, ctx: Any, kubectl: Any) -> dict[str, Any]:
        with (
            patch_live_validation_helper("_register_job", self.register),
            patch_live_validation_helper("_submit_api_transport_job", self.submit),
            patch_live_validation_helper("_wait_for_owned_job_appearance", return_value={}),
            patch_live_validation_helper("_wait_for_owned_job_terminal", self.terminal),
            patch_live_validation_helper("_get_owned_job", self.get_job),
            patch_live_validation_helper("_read_owned_job_pods", self.read_pods),
            patch_live_validation_helper("_delete_owned_job", self.delete_job),
            patch.object(probe, "time", FakeClock()),
        ):
            return probe.run_pod_terminations_probe(ctx, kubectl)


class FakeKubectl:
    """``kubectl delete --raw`` and ``kubectl create --raw .../eviction`` against a Cluster."""

    def __init__(self, cluster: Cluster) -> None:
        self.cluster = cluster
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self.answers: list[tuple[int, str]] = []

    def __call__(self, *argv: str, timeout: float, input: str) -> tuple[int, str, str]:
        body = json.loads(input)
        self.calls.append((argv, body))
        assert argv[2:] == ("--filename", "-")
        if self.answers:
            code, stderr = self.answers.pop(0)
            return code, "", stderr
        path = argv[1].removeprefix("--raw=")
        if argv[0] == "delete":
            assert path == "/api/v1/namespaces/gco-jobs/pods/oom-a"
            assert body["kind"] == "DeleteOptions"
            self.cluster.on_delete("oom-a", body["preconditions"]["uid"])
        else:
            assert (argv[0], path) == (
                "create",
                "/api/v1/namespaces/gco-jobs/pods/evict-a/eviction",
            )
            assert body["kind"] == "Eviction"
            assert body["metadata"] == {"name": "evict-a", "namespace": "gco-jobs"}
            self.cluster.on_evict("evict-a", body["deleteOptions"]["preconditions"]["uid"])
        return 0, "{}", ""


def _run(cluster: Cluster | None = None, kubectl: FakeKubectl | None = None) -> dict[str, Any]:
    cluster = cluster or Cluster()
    return cluster.run(_ctx(), kubectl or FakeKubectl(cluster))


class TestProbe:
    def test_both_records_outlast_their_pods(self) -> None:
        cluster = Cluster()
        kubectl = FakeKubectl(cluster)
        evidence = cluster.run(_ctx(), kubectl)

        assert evidence["region"] == "us-east-1"
        oom = evidence["oom"]
        assert (oom["job"], oom["uid"], oom["pod"]) == (
            "gco-live-pod-terminations-oom-run-123",
            "uid-pod-terminations-oom",
            "oom-a",
        )
        assert oom["listed_when_recorded"] is True
        assert oom["deleted_by_probe"] is True
        assert oom["pods_listed_after"] == []
        assert oom["record_before_deletion"]["deleted_at"] is None
        assert oom["record"]["deleted_at"] == "2026-01-15T10:05:00Z"
        assert oom["record"]["containers"][0]["reason"] == "OOMKilled"
        eviction = evidence["eviction"]
        assert eviction["pod"] == "evict-a"
        # The Job replaced the evicted pod, as the policy it carries says.
        assert eviction["pods_listed_after"] == ["evict-b"]
        assert eviction["record"]["disruption_target"]["reason"] == "EvictionByEvictionAPI"
        assert eviction["record"]["containers"][0]["exitCode"] == 143
        assert cluster.submitted == [probe.OOM_MANIFEST, probe.EVICT_MANIFEST]
        assert cluster.deleted == [
            "gco-live-pod-terminations-oom-run-123",
            "gco-live-pod-terminations-evict-run-123",
        ]
        assert [argv[0] for argv, _ in kubectl.calls] == ["delete", "create"]

    def test_a_job_an_earlier_attempt_left_is_replaced(self) -> None:
        cluster = Cluster()
        left = {"name": "gco-live-pod-terminations-oom-run-123", "uid": "old", "deleted": False}
        cluster.previous = {OOM: left, EVICT: {"name": "x", "uid": "older", "deleted": True}}
        _run(cluster)
        # The left Job was deleted before the new one was submitted; the
        # already-deleted one was not deleted again.
        assert cluster.deleted[0] == "gco-live-pod-terminations-oom-run-123"
        assert len(cluster.deleted) == 3

    def test_an_oom_pod_gone_before_the_probe_looked_is_still_held_to_its_record(self) -> None:
        cluster = Cluster()
        cluster.pod_lists[OOM] = [[]]
        kubectl = FakeKubectl(cluster)
        kubectl.answers = [(1, NOT_FOUND)]
        cluster.blocks[OOM] = [_block(_record("oom-a")), _block(_record("oom-a", deleted=True))]
        evidence = cluster.run(_ctx(), kubectl)
        assert evidence["oom"]["listed_when_recorded"] is False
        assert evidence["oom"]["deleted_by_probe"] is False

    def test_a_node_not_named_after_its_instance_and_a_node_without_labels(self) -> None:
        cluster = Cluster()
        node = "ip-10-0-1-7.ec2.internal"
        cluster.pod_lists[OOM] = [[_pod("oom-a", OOM, node=node, labels={})]]
        cluster.blocks[OOM] = [_block(_record("oom-a", node=node))]
        cluster.after_delete = [_block(_record("oom-a", node=node, deleted=True))]
        evidence = _run(cluster)
        assert evidence["oom"]["record"]["instance_id"] == NODE

    def test_a_job_that_succeeded_fails(self) -> None:
        cluster = Cluster()
        cluster.status = "succeeded"
        with pytest.raises(RuntimeError, match="succeeded, but its container should have been"):
            _run(cluster)
        assert cluster.deleted == []

    def test_a_record_that_never_comes_times_out_with_what_was_seen(self) -> None:
        cluster = Cluster()
        cluster.blocks[OOM] = [_block(_record("oom-a", reason="Error", exit_code=1))]
        with pytest.raises(TimeoutError, match=r"recorded no OOMKilled pod within 300s; records"):
            _run(cluster)

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            ({"phase": "Running"}, "phase 'Running', not 'Failed'"),
            ({"instance_id": "ip-10-0-1-7"}, "instance_id 'ip-10-0-1-7' is not an EC2 instance ID"),
            ({"zone": None}, "no zone"),
            ({"instance_type": "c7g.large"}, "instance_type 'c7g.large', but the pods route says"),
        ],
    )
    def test_a_wrong_oom_record_fails(self, fields: dict[str, Any], message: str) -> None:
        cluster = Cluster()
        cluster.blocks[OOM] = [_block(_record("oom-a", **fields))]
        with pytest.raises(RuntimeError, match=message):
            _run(cluster)
        assert cluster.deleted == []

    def test_an_oom_exit_code_other_than_137_fails(self) -> None:
        cluster = Cluster()
        cluster.blocks[OOM] = [_block(_record("oom-a", exit_code=1))]
        with pytest.raises(RuntimeError, match="exitCode 1, not 137"):
            _run(cluster)

    def test_a_record_that_changes_once_the_pod_is_gone_fails(self) -> None:
        cluster = Cluster()
        cluster.after_delete = [_block(_record("oom-a", reason="Error", deleted=True))]
        with pytest.raises(RuntimeError, match="once the pod was gone: reason 'Error'"):
            _run(cluster)

    def test_a_deletion_never_recorded_times_out(self) -> None:
        cluster = Cluster()
        cluster.after_delete = [_block(_record("oom-a"))]
        with pytest.raises(TimeoutError, match="did not record the deletion of oom-a"):
            _run(cluster)

    def test_a_pod_the_route_keeps_listing_times_out(self) -> None:
        cluster = Cluster()
        original = cluster.on_delete

        def stays(pod: str, uid: str) -> None:
            original(pod, uid)
            cluster.pod_lists[OOM] = [[_pod("oom-a", OOM)]]

        cluster.on_delete = stays  # type: ignore[method-assign]
        with pytest.raises(TimeoutError, match="Get Job Pods still lists oom-a within 180s"):
            _run(cluster)

    def test_a_record_lost_once_the_pod_is_gone_fails(self) -> None:
        cluster = Cluster()
        lost = _block()
        cluster.after_delete = [_block(_record("oom-a", deleted=True)), lost]
        with pytest.raises(RuntimeError, match="lost the record of oom-a once it was gone"):
            _run(cluster)

    def test_routes_that_disagree_fail(self) -> None:
        cluster = Cluster()
        cluster.pods_block = _block(_record("oom-a", exit_code=1, deleted=True))
        with pytest.raises(RuntimeError, match=r"Get Job Pods reports oom-a .* but Get Job as"):
            _run(cluster)

    def test_a_pods_route_that_cannot_read_the_job_fails(self) -> None:
        cluster = Cluster()
        cluster.pods_error = "Job read failed: 403 Forbidden"
        with pytest.raises(RuntimeError, match=r"could not read Job .*: Job read failed: 403"):
            _run(cluster)

    def test_a_job_gone_while_its_record_is_awaited_fails(self) -> None:
        cluster = Cluster()
        cluster.missing.add(OOM)
        with pytest.raises(RuntimeError, match="disappeared before its pod termination records"):
            _run(cluster)

    def test_a_job_gone_before_the_last_read_fails(self) -> None:
        cluster = Cluster()
        original = cluster.on_delete

        def deletes_the_job(pod: str, uid: str) -> None:
            original(pod, uid)
            cluster.blocks[OOM] = [_block(_record("oom-a", deleted=True))]
            # The read that finds the deletion, then the Job is gone.
            cluster.job_reads_left = 1

        cluster.on_delete = deletes_the_job  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="disappeared before its records were read"):
            _run(cluster)

    def test_a_refused_deletion_fails_and_keeps_kubectls_answer(self) -> None:
        cluster = Cluster()
        kubectl = FakeKubectl(cluster)
        kubectl.answers = [(1, "Error from server (Conflict): the UID in the precondition")]
        ctx = _ctx()
        with pytest.raises(KubectlError, match=r"kubectl delete failed with exit 1: .*Conflict"):
            cluster.run(ctx, kubectl)

    def test_an_eviction_reason_other_than_the_api_fails(self) -> None:
        cluster = Cluster()
        cluster.after_evict = [
            _block(
                _record(
                    "evict-a",
                    reason="Error",
                    exit_code=143,
                    deleted=True,
                    disruption="PreemptionByScheduler",
                )
            )
        ]
        with pytest.raises(
            RuntimeError, match="'PreemptionByScheduler', not 'EvictionByEvictionAPI'"
        ):
            _run(cluster)
        assert cluster.deleted == []

    def test_a_pod_gone_before_its_eviction_fails(self) -> None:
        cluster = Cluster()
        kubectl = FakeKubectl(cluster)
        original = kubectl.__call__

        def evict_finds_nothing(*argv: str, timeout: float, input: str) -> tuple[int, str, str]:
            if argv[0] == "create":
                return 1, "", NOT_FOUND
            return original(*argv, timeout=timeout, input=input)

        with pytest.raises(RuntimeError, match="evict-a was gone before it could be evicted"):
            cluster.run(_ctx(), evict_finds_nothing)

    def test_a_pod_that_never_runs_times_out(self) -> None:
        cluster = Cluster()
        cluster.pod_lists[EVICT] = [[_pod("evict-a", EVICT, phase="Pending", state="waiting")]]
        with pytest.raises(TimeoutError, match=r"No pod of Job .* ran within 600s"):
            _run(cluster)


class TestHelpers:
    def test_records_and_containers_tolerate_odd_shapes(self) -> None:
        assert probe._records({"pod_terminations": None}) == []
        assert probe._records({"pod_terminations": {"pods": "junk"}}) == []
        assert probe._record_container({"containers": None}) == {}
        assert probe._record_container({"containers": [{"name": "other"}]}) == {}
        assert probe._pod_name({}) == ""

    def test_a_record_without_node_facts_names_each_gap(self) -> None:
        problems = probe._placement_problems({"instance_id": None}, None)
        assert problems == [
            "instance_id None is not an EC2 instance ID",
            "no node",
            "no instance_type",
            "no capacity_type",
            "no zone",
        ]


class TestAction:
    def test_runs_the_probe_in_the_first_regions_session_and_checkpoints_it(self) -> None:
        ctx = _ctx()
        session = MagicMock()
        session.__enter__.return_value = "kubectl"
        with (
            patch.object(action, "cluster_kubectl", return_value=session) as opened,
            patch.object(action, "run_pod_terminations_probe", return_value={"ok": True}) as run,
        ):
            evidence = action.action_pod_terminations(ctx)  # type: ignore[arg-type]
        assert evidence == {"ok": True}
        opened.assert_called_once_with(ctx, "us-east-1")
        run.assert_called_once_with(ctx, "kubectl")
        assert ctx.checkpoint.state["pod_terminations_validation"] == {"ok": True}
        ctx.persist.assert_called_once_with()


class TestManifests:
    @pytest.mark.parametrize(
        ("filename", "path"),
        [(probe.OOM_MANIFEST, OOM), (probe.EVICT_MANIFEST, EVICT)],
    )
    def test_the_shipped_policy_admits_each_job(self, filename: str, path: str) -> None:
        context = json.loads((ROOT / "cdk.json").read_text(encoding="utf-8"))["context"]
        manifests, name, namespace = checks_jobs._load_manifest(_ctx(), filename)  # type: ignore[arg-type]
        (job,) = manifests
        assert (name, namespace) == (f"gco-live-{path}-run-123", "gco-jobs")
        assert job["metadata"]["labels"]["gco.aws/validation-path"] == path
        assert job["spec"]["template"]["metadata"]["labels"]["gco.aws/validation-path"] == path
        policy = JobValidationPolicy.from_cdk_context(context)
        assert admit_manifest(job, policy, runtime_class_exists=lambda name: True) == (True, None)
        (container,) = job["spec"]["template"]["spec"]["containers"]
        assert container["name"] == probe.CONTAINER
        # The records live on the Job: it must outlast every read after its pod.
        ttl = job["spec"]["ttlSecondsAfterFinished"]
        assert ttl > 2 * probe.RECORD_TIMEOUT_SECONDS + probe.POD_GONE_TIMEOUT_SECONDS

    def test_the_oom_job_is_killed_at_its_limit_and_the_other_exits_on_sigterm(self) -> None:
        oom = yaml.safe_load((MANIFESTS / probe.OOM_MANIFEST).read_text(encoding="utf-8"))
        (container,) = oom["spec"]["template"]["spec"]["containers"]
        assert container["command"] == ["tail", "/dev/zero"]
        assert container["resources"]["limits"]["memory"] == "16Mi"
        evict = yaml.safe_load((MANIFESTS / probe.EVICT_MANIFEST).read_text(encoding="utf-8"))
        spec = evict["spec"]["template"]["spec"]
        (container,) = spec["containers"]
        assert "trap 'exit 143' TERM" in container["command"][-1]
        assert spec["terminationGracePeriodSeconds"] == 10
        # A Job that keeps running after the eviction stops by itself.
        assert evict["spec"]["activeDeadlineSeconds"] <= 1800
