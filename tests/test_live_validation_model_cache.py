"""Credential-free tests for the inference action's proof that a deleted endpoint's
model cache leaves EFS. `scripts/live_release_validation/checks/inference_model_cache.py`
and its hooks in the inference lifecycle: the Triton leg, deployed with an S3
`--model-source`, must have `/models/<endpoint>` on the `efs-claim` volume
while it serves, and neither `/models/<endpoint>` nor `/models/<endpoint>-canary`
once its record is purged. Pinned here: the probe pod's shape (read-only claim,
`ls` as literal argv on the AWS CLI image `model-sync` uses, restricted, no
token, run-labelled) and that it reads the directories the monitor's cleanup
Job removes; success, a cache missing while serving, a cache left behind with
and without the monitor's recorded `model_cache_cleanup`, a verdict that stays
failed on a retry, a refused or unlaunchable pod create, a failed, stuck or
vanished probe pod, unreadable output, a probe pod that cannot be deleted, a
retry after an interrupted attempt (the leftover pod deleted first, a pod
without this run's labels left alone), the step order in the lifecycle, the
incarnation rotation and the summary counters.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from gco.services.inference_monitor_cleanup import MODEL_CACHE_OWNER_ID, _model_cache_directories
from gco.services.inference_monitor_deployments import (
    AWS_CLI_IMAGE,
    MODEL_CACHE_CLAIM,
    MODEL_CACHE_MOUNT_DIR,
)
from scripts.live_release_validation.checks import inference as lifecycle_module
from scripts.live_release_validation.checks import inference_inventory as inventory_module
from scripts.live_release_validation.checks import inference_model_cache as model_cache_module
from scripts.live_release_validation.checks import inference_runtime as runtime_module
from scripts.live_release_validation.checks import inference_scenarios as scenarios_module
from scripts.live_release_validation.checks.inference import (
    EndpointPlan,
    ManagedInferenceLifecycle,
    ManagedInferenceValidationError,
)
from scripts.live_release_validation.checks.inference_model_cache import (
    MODEL_CACHE_PROBE_TIMEOUT_SECONDS,
    model_cache_entries,
    model_cache_probe_pod_name,
)
from tests.test_live_validation_inference import (
    LIFECYCLE_ID,
    _FakeTable,
    _lifecycle,
    _owned_item,
)

REGION = "us-east-1"
NAMESPACE = "gco-inference"
RUN_LABEL = "managed-test"


class FakeModelCacheCluster:
    """kubectl for the probe: its pods, the EFS volume they list, and an empty inventory.

    ``volume`` holds the entries ``ls -1A /models`` prints. A created probe pod
    reports the statuses in ``statuses`` one read at a time (the last one
    sticks). ``overrides`` replaces the answer of one verb (``create``,
    ``logs``, ``delete``, ``get-pod``) with a result or an exception to raise.
    Every other read is an empty list, plus the probe pods for ``get pods``,
    so the endpoint's inventory sees a probe pod that is still there.
    """

    def __init__(
        self,
        *,
        volume: tuple[str, ...] = (),
        statuses: tuple[dict[str, Any], ...] = ({"phase": "Succeeded"},),
        fallback: Any = None,
    ) -> None:
        self.volume: set[str] = set(volume)
        self.statuses = list(statuses)
        self.pods: dict[str, dict[str, Any]] = {}
        self.created: list[dict[str, Any]] = []
        self.calls: list[tuple[str, ...]] = []
        self.overrides: dict[str, Any] = {}
        #: Answers every call that is not the probe's, when set.
        self.fallback = fallback
        self._reads: dict[str, list[dict[str, Any]]] = {}

    def leave(self, name: str, *, labels: dict[str, str] | None = None) -> None:
        """A probe pod an earlier, interrupted attempt left behind."""
        self.pods[name] = {
            "metadata": {
                "name": name,
                "namespace": NAMESPACE,
                "labels": labels
                if labels is not None
                else {
                    "app.kubernetes.io/name": "gco-live-release-validation",
                    "gco.aws/validation-run": RUN_LABEL,
                    "gco.aws/validation-path": "model-cache",
                },
            },
            "status": {"phase": "Succeeded"},
        }

    def _override(self, verb: str) -> tuple[int, str, str] | None:
        result = self.overrides.get(verb)
        if isinstance(result, BaseException):
            raise result
        if callable(result):
            return result()
        return result

    def __call__(
        self, *args: str, timeout: float | None = None, **kwargs: Any
    ) -> tuple[int, str, str]:
        self.calls.append(args)
        if args[0] == "create":
            if (result := self._override("create")) is not None:
                return result
            body = json.loads(kwargs["input"])
            name = body["metadata"]["name"]
            if name in self.pods:
                return 1, "", f'Error from server (AlreadyExists): pods "{name}" already exists'
            self.created.append(body)
            self.pods[name] = body
            self._reads[name] = list(self.statuses)
            return 0, f"pod/{name} created\n", ""
        if args[:2] == ("get", "pod"):
            if (result := self._override("get-pod")) is not None:
                return result
            pod = self.pods.get(args[2])
            if pod is None:
                return 1, "", f'Error from server (NotFound): pods "{args[2]}" not found'
            reads = self._reads.get(args[2])
            if reads:
                pod = {**pod, "status": reads[0]}
                if len(reads) > 1:
                    reads.pop(0)
            return 0, json.dumps(pod), ""
        if args[0] == "logs":
            if (result := self._override("logs")) is not None:
                return result
            return 0, "".join(f"{entry}\n" for entry in sorted(self.volume)), ""
        if args[:2] == ("delete", "pod"):
            if (result := self._override("delete")) is not None:
                return result
            self.pods.pop(args[2], None)
            return 0, f'pod "{args[2]}" deleted\n', ""
        if self.fallback is not None:
            return self.fallback(*args, timeout=timeout, **kwargs)
        items = list(self.pods.values()) if args[:2] == ("get", "pods") else []
        return 0, json.dumps({"items": items}), ""


class _Clock:
    """``time`` for every module of the lifecycle: sleeping advances it."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(seconds, 1.0)


def _clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    for module in (
        lifecycle_module,
        inventory_module,
        runtime_module,
        scenarios_module,
        model_cache_module,
    ):
        monkeypatch.setattr(module, "time", clock)
    return clock


def _triton(
    tmp_path: Path, cluster: FakeModelCacheCluster, *, table: _FakeTable | None = None
) -> tuple[ManagedInferenceLifecycle, EndpointPlan, dict[str, Any]]:
    """The lifecycle and the Triton leg, which serves from an S3 model source."""
    runner, plans, records, _ = _lifecycle(tmp_path, table=table, kubectl=cluster)
    (index,) = [i for i, plan in enumerate(plans) if plan.runtime.uses_model_registry]
    records[index]["lifecycle_id"] = LIFECYCLE_ID
    return runner, plans[index], records[index]


# ─── The probe pod ─────────────────────────────────────────────────


def test_the_probe_pod_lists_the_volume_read_only_restricted_and_run_labelled(
    tmp_path: Path,
) -> None:
    cluster = FakeModelCacheCluster(volume=("other",))
    runner, plan, record = _triton(tmp_path, cluster)

    runner.verify_model_cache_removed(plan, record)

    (pod,) = cluster.created
    name = model_cache_probe_pod_name(plan.name)
    assert pod["apiVersion"] == "v1" and pod["kind"] == "Pod"
    assert pod["metadata"] == {
        "name": name,
        "namespace": NAMESPACE,
        "labels": {
            "app.kubernetes.io/name": "gco-live-release-validation",
            "gco.aws/validation-run": RUN_LABEL,
            "gco.aws/validation-path": "model-cache",
        },
        "annotations": {"karpenter.sh/do-not-disrupt": "true"},
    }
    spec = pod["spec"]
    assert spec["restartPolicy"] == "Never"
    assert spec["activeDeadlineSeconds"] == MODEL_CACHE_PROBE_TIMEOUT_SECONDS
    assert spec["automountServiceAccountToken"] is False
    assert spec["enableServiceLinks"] is False
    assert "serviceAccountName" not in spec
    assert spec["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": MODEL_CACHE_OWNER_ID,
        "runAsGroup": MODEL_CACHE_OWNER_ID,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    (container,) = spec["containers"]
    assert container["image"] == AWS_CLI_IMAGE
    assert container["command"] == ["ls"]
    assert container["args"] == ["-1A", "--", MODEL_CACHE_MOUNT_DIR]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert container["resources"] == {
        "requests": {"cpu": "50m", "memory": "64Mi"},
        "limits": {"cpu": "500m", "memory": "128Mi"},
    }
    assert container["volumeMounts"] == [
        {"name": "model-storage", "mountPath": MODEL_CACHE_MOUNT_DIR, "readOnly": True}
    ]
    assert spec["volumes"] == [
        {
            "name": "model-storage",
            "persistentVolumeClaim": {"claimName": MODEL_CACHE_CLAIM, "readOnly": True},
        }
    ]


def test_the_probe_reads_the_directories_the_monitors_cleanup_job_removes() -> None:
    name = "gco-mi-0123456789abcdef-triton-baseline"
    assert tuple(f"{MODEL_CACHE_MOUNT_DIR}/{entry}" for entry in model_cache_entries(name)) == (
        _model_cache_directories(name, ())
    )
    assert (MODEL_CACHE_CLAIM, MODEL_CACHE_MOUNT_DIR) == ("efs-claim", "/models")
    assert model_cache_probe_pod_name(name) == f"{name}-cache-probe"


# ─── While the endpoint serves ─────────────────────────────────────


def test_a_serving_leg_finds_its_cache_and_deletes_the_probe(tmp_path: Path) -> None:
    runner, plan, record = _triton(tmp_path, FakeModelCacheCluster())
    cluster = runner.kubectl
    cluster.volume.update({plan.name, "another-endpoint"})
    name = model_cache_probe_pod_name(plan.name)

    runner.verify_model_cache_present(plan, record)

    assert record["model_cache"]["present"] == {
        "phase": "verified",
        "directory": f"/models/{plan.name}",
    }
    assert record["model_cache"]["probe"] == {
        "pod": name,
        "namespace": NAMESPACE,
        "step": "present",
        "deleted": True,
    }
    assert [call[:2] for call in cluster.calls] == [
        ("create", "--namespace"),
        ("get", "pod"),
        ("logs", name),
        ("get", "pod"),
        ("delete", "pod"),
    ]
    assert "--wait=true" in cluster.calls[-1]
    assert cluster.pods == {}
    # Verified: a resume does not probe again.
    runner.verify_model_cache_present(plan, record)
    assert len(cluster.calls) == 5


def test_a_serving_leg_without_its_cache_fails_naming_region_endpoint_and_directory(
    tmp_path: Path,
) -> None:
    cluster = FakeModelCacheCluster(volume=("another-endpoint",))
    runner, plan, record = _triton(tmp_path, cluster)

    with pytest.raises(ManagedInferenceValidationError) as raised:
        runner.verify_model_cache_present(plan, record)

    assert str(raised.value) == (
        f"managed inference endpoint {plan.name} in {REGION} is serving, but its model "
        f"cache /models/{plan.name} is not on the efs-claim volume"
    )
    assert record["model_cache"]["present"]["phase"] == "missing"
    assert cluster.pods == {}


def test_legs_without_an_s3_model_source_have_no_model_cache_step(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster()
    runner, plans, records, _ = _lifecycle(tmp_path, kubectl=cluster)
    for plan, record in zip(plans, records, strict=True):
        if plan.runtime.uses_model_registry:
            continue
        record["lifecycle_id"] = LIFECYCLE_ID
        runner.verify_model_cache_present(plan, record)
        runner.verify_model_cache_removed(plan, record)
        assert "model_cache" not in record
    assert cluster.calls == []


# ─── After the purge ───────────────────────────────────────────────


def test_a_cache_gone_after_the_purge_is_verified(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster(volume=("another-endpoint",))
    runner, plan, record = _triton(tmp_path, cluster)

    runner.verify_model_cache_removed(plan, record)

    assert record["model_cache"]["removed"] == {
        "phase": "verified",
        "present": [],
        "cleanup_outcome": None,
    }
    assert record["model_cache"]["probe"]["step"] == "removed"
    assert record["model_cache"]["probe"]["deleted"] is True
    assert cluster.pods == {}
    # Verified: a later cleanup attempt does not probe again.
    calls = len(cluster.calls)
    runner.verify_model_cache_removed(plan, record)
    assert len(cluster.calls) == calls


def test_a_cache_left_behind_fails_naming_region_endpoint_and_what_was_seen(
    tmp_path: Path,
) -> None:
    cluster = FakeModelCacheCluster()
    runner, plan, record = _triton(tmp_path, cluster)
    cluster.volume.update({plan.name, "another-endpoint"})

    with pytest.raises(ManagedInferenceValidationError) as raised:
        runner.verify_model_cache_removed(plan, record)

    assert str(raised.value) == (
        f"managed inference endpoint {plan.name} in {REGION} left its model cache on the "
        f"efs-claim volume after its deletion: /models/{plan.name} still there (no "
        "model_cache_cleanup was read before the record was purged)"
    )
    assert record["model_cache"]["removed"]["phase"] == "left-behind"
    assert record["model_cache"]["removed"]["present"] == [f"/models/{plan.name}"]
    # The probe pod is gone even though the check failed.
    assert cluster.pods == {}


def test_a_failed_cleanup_job_is_named_with_every_directory_it_left(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster()
    runner, plan, record = _triton(tmp_path, cluster)
    cluster.volume.update({plan.name, f"{plan.name}-canary"})
    # The absence proof's strong read saw the monitor give up before the purge.
    deleting = {
        **_owned_item(runner.settings, plan, runner.owner_nonce),
        "desired_state": "deleted",
        "deletion_generation": "deletion-1",
        "region_status": {
            REGION: {
                "state": "deleting",
                "lifecycle_id": LIFECYCLE_ID,
                "deletion_generation": "deletion-1",
                "model_cache_cleanup": "failed",
            }
        },
    }
    runner.observe_model_cache_cleanup(record, deleting)

    with pytest.raises(ManagedInferenceValidationError, match="still there") as raised:
        runner.verify_model_cache_removed(plan, record)

    assert (
        f"/models/{plan.name}, /models/{plan.name}-canary still there (the monitor last "
        "recorded model_cache_cleanup: failed)"
    ) in str(raised.value)
    assert record["model_cache"]["removed"]["cleanup_outcome"] == "failed"


def test_a_cache_seen_left_behind_fails_every_later_attempt_without_a_new_probe(
    tmp_path: Path,
) -> None:
    cluster = FakeModelCacheCluster()
    runner, plan, record = _triton(tmp_path, cluster)
    cluster.volume.add(plan.name)
    with pytest.raises(ManagedInferenceValidationError) as first:
        runner.verify_model_cache_removed(plan, record)
    calls = len(cluster.calls)
    # Someone removes the directory by hand before the run is resumed.
    cluster.volume.clear()

    with pytest.raises(ManagedInferenceValidationError) as again:
        runner.verify_model_cache_removed(plan, record)

    assert str(again.value) == str(first.value)
    assert len(cluster.calls) == calls
    record["model_cache"]["removed"].pop("error")
    with pytest.raises(ManagedInferenceValidationError, match="model cache was left behind"):
        runner.verify_model_cache_removed(plan, record)


def test_no_probe_for_an_incarnation_in_which_no_endpoint_was_seen(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster()
    runner, plan, record = _triton(tmp_path, cluster)
    record["lifecycle_id"] = None

    runner.verify_model_cache_removed(plan, record)

    assert cluster.calls == []
    assert "removed" not in record["model_cache"]


# ─── Probe failures ────────────────────────────────────────────────


def test_a_refused_probe_create_fails_and_leaves_nothing(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster()
    cluster.overrides["create"] = (1, "", 'admission webhook "x" denied the request')
    runner, plan, record = _triton(tmp_path, cluster)
    name = model_cache_probe_pod_name(plan.name)

    with pytest.raises(ManagedInferenceValidationError) as raised:
        runner.verify_model_cache_removed(plan, record)

    assert str(raised.value) == (
        f"managed inference model cache probe pod {NAMESPACE}/{name} in {REGION} could not "
        "be created (kubectl exit 1); inspect the private checkpoint"
    )
    assert record["last_kubectl_error"]["stderr"] == 'admission webhook "x" denied the request'
    assert record["last_kubectl_error"]["argv"] == [
        "create",
        "--namespace",
        NAMESPACE,
        "--filename",
        "-",
    ]
    # Nothing was created; the probe record is closed by the read that shows it.
    assert record["model_cache"]["probe"]["deleted"] is True
    assert "removed" not in record["model_cache"]


def test_kubectl_that_cannot_run_is_recorded_and_fails_the_probe(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster()
    cluster.overrides["create"] = OSError("kubectl vanished")
    runner, plan, record = _triton(tmp_path, cluster)

    with pytest.raises(ManagedInferenceValidationError, match="could not run kubectl"):
        runner.verify_model_cache_removed(plan, record)

    assert {"stage": "model-cache-probe", "error": "OSError: kubectl vanished"} in record[
        "failures"
    ]


def test_a_failed_probe_pod_is_reported_with_its_output(tmp_path: Path) -> None:
    failed = {
        "phase": "Failed",
        "containerStatuses": [
            {"state": {"terminated": {"exitCode": 2, "reason": "Error"}}},
        ],
    }
    cluster = FakeModelCacheCluster(statuses=(failed,))
    cluster.overrides["logs"] = (
        0,
        "ls: cannot access '/models': Transport endpoint is not connected\n",
        "",
    )
    runner, plan, record = _triton(tmp_path, cluster)

    with pytest.raises(ManagedInferenceValidationError) as raised:
        runner.verify_model_cache_removed(plan, record)

    assert str(raised.value).endswith(
        "failed (phase Failed; exit code 2 (Error)): ls: cannot access '/models': Transport "
        "endpoint is not connected"
    )
    assert cluster.pods == {}

    cluster.overrides["logs"] = (1, "", "container not found")
    with pytest.raises(ManagedInferenceValidationError, match=r"\(Error\)\): container not found"):
        runner.verify_model_cache_removed(plan, record)
    cluster.overrides["logs"] = (0, "", "")
    with pytest.raises(ManagedInferenceValidationError, match=r"\(Error\)\): no output"):
        runner.verify_model_cache_removed(plan, record)


def test_a_probe_pod_that_never_runs_times_out_naming_what_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending = {
        "phase": "Pending",
        "conditions": [
            "corrupt",
            {"type": "Ready", "status": "False"},
            {
                "type": "PodScheduled",
                "status": "False",
                "reason": "Unschedulable",
                "message": "0/3 nodes are available",
            },
        ],
    }
    cluster = FakeModelCacheCluster(statuses=(pending,))
    runner, plan, record = _triton(tmp_path, cluster)
    clock = _clock(monkeypatch)

    with pytest.raises(ManagedInferenceValidationError) as raised:
        runner.verify_model_cache_removed(plan, record)

    assert str(raised.value).endswith(
        f"did not finish within {MODEL_CACHE_PROBE_TIMEOUT_SECONDS}s (phase Pending; "
        "unschedulable: 0/3 nodes are available)"
    )
    assert clock.sleeps and set(clock.sleeps) == {1.0}
    assert cluster.pods == {}


def test_a_probe_pod_that_vanishes_or_whose_output_cannot_be_read_fails(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster()
    runner, plan, record = _triton(tmp_path, cluster)
    gone = (1, "", 'Error from server (NotFound): pods "x" not found')
    cluster.overrides["get-pod"] = gone

    with pytest.raises(ManagedInferenceValidationError, match="disappeared before it listed"):
        runner.verify_model_cache_removed(plan, record)

    del cluster.overrides["get-pod"]
    cluster.pods.clear()
    record["model_cache"]["probe"]["deleted"] = True
    cluster.overrides["logs"] = (1, "", "the server is unavailable")
    with pytest.raises(ManagedInferenceValidationError, match="output could not be read"):
        runner.verify_model_cache_removed(plan, record)
    assert record["last_kubectl_error"]["stderr"] == "the server is unavailable"
    assert cluster.pods == {}


def test_a_probe_pod_that_cannot_be_deleted_fails_the_step_and_is_deleted_on_retry(
    tmp_path: Path,
) -> None:
    cluster = FakeModelCacheCluster(volume=("another-endpoint",))
    cluster.overrides["delete"] = (1, "", "timed out waiting for the condition")
    runner, plan, record = _triton(tmp_path, cluster)
    name = model_cache_probe_pod_name(plan.name)

    with pytest.raises(ManagedInferenceValidationError) as raised:
        runner.verify_model_cache_removed(plan, record)

    assert str(raised.value) == (
        f"managed inference model cache probe pod in {REGION} could not be deleted "
        f"(kubectl delete of {NAMESPACE}/{name} exited 1); inspect the private checkpoint"
    )
    # The verdict was recorded before the deletion, so the retry only deletes.
    assert record["model_cache"]["removed"]["phase"] == "verified"
    assert record["model_cache"]["probe"]["deleted"] is False
    assert name in cluster.pods

    del cluster.overrides["delete"]
    runner.clear_model_cache_probe(record)
    runner.verify_model_cache_removed(plan, record)
    assert record["model_cache"]["probe"]["deleted"] is True
    assert cluster.pods == {}
    assert len(cluster.created) == 1


# ─── Retries after a partial run ───────────────────────────────────


def test_a_retry_deletes_the_probe_pod_an_interrupted_attempt_left(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster(volume=("another-endpoint",))
    runner, plan, record = _triton(tmp_path, cluster)
    name = model_cache_probe_pod_name(plan.name)
    # The attempt was interrupted after the create: the pod and its record remain.
    record["model_cache"] = {
        "probe": {"pod": name, "namespace": NAMESPACE, "step": "removed", "deleted": False}
    }
    cluster.leave(name)

    runner.verify_model_cache_removed(plan, record)

    assert [call[:3] for call in cluster.calls[:3]] == [
        ("get", "pod", name),
        ("delete", "pod", name),
        ("create", "--namespace", NAMESPACE),
    ]
    assert record["model_cache"]["removed"]["phase"] == "verified"
    assert len(cluster.created) == 1
    assert cluster.pods == {}


def test_a_pod_at_the_probe_name_without_this_runs_labels_is_left_alone(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster()
    runner, plan, record = _triton(tmp_path, cluster)
    name = model_cache_probe_pod_name(plan.name)
    record["model_cache"] = {
        "probe": {"pod": name, "namespace": NAMESPACE, "step": "removed", "deleted": False}
    }
    cluster.leave(name, labels={"gco.aws/validation-run": "another-run"})

    with pytest.raises(ManagedInferenceValidationError, match="does not carry this run's probe"):
        runner.verify_model_cache_removed(plan, record)

    assert name in cluster.pods
    assert not any(call[0] == "delete" for call in cluster.calls)
    assert cluster.created == []


def test_a_corrupt_or_unreadable_probe_record_fails_the_clear(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster()
    runner, plan, record = _triton(tmp_path, cluster)
    record["model_cache"] = {"probe": {"pod": None, "namespace": NAMESPACE, "deleted": False}}
    with pytest.raises(ManagedInferenceValidationError, match="probe pod record is invalid"):
        runner.clear_model_cache_probe(record)

    record["model_cache"]["probe"]["pod"] = model_cache_probe_pod_name(plan.name)
    cluster.overrides["get-pod"] = (1, "", "Unable to connect to the server")
    with pytest.raises(ManagedInferenceValidationError, match=r"-cache-probe could not be read\)"):
        runner.clear_model_cache_probe(record)
    assert record["model_cache"]["probe"]["deleted"] is False
    assert record["last_kubectl_error"]["stderr"] == "Unable to connect to the server"

    # A delete that cannot even run leaves the record open for the next attempt.
    del cluster.overrides["get-pod"]
    cluster.leave(record["model_cache"]["probe"]["pod"])
    cluster.overrides["delete"] = OSError("kubectl vanished")
    with pytest.raises(ManagedInferenceValidationError, match="could not run\\)"):
        runner.clear_model_cache_probe(record)
    assert record["model_cache"]["probe"]["deleted"] is False

    # Records without model cache evidence have nothing to clear.
    runner.clear_model_cache_probe({"model_cache": "corrupt"})
    runner.clear_model_cache_probe({})


def test_cleanup_deletes_a_leftover_probe_before_the_absence_proof_counts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = FakeModelCacheCluster(volume=("another-endpoint",))
    runner, plan, record = _triton(tmp_path, cluster)
    _clock(monkeypatch)
    name = model_cache_probe_pod_name(plan.name)
    # A run interrupted during the presence probe, resumed into cleanup.
    record["model_cache"] = {
        "present": {"phase": "verified", "directory": f"/models/{plan.name}"},
        "probe": {"pod": name, "namespace": NAMESPACE, "step": "present", "deleted": False},
    }
    cluster.leave(name)
    # The endpoint's inventory counts the probe pod, so a leftover blocks absence.
    assert runner.kubernetes_inventory(record)["pods"] == [name]
    start = len(cluster.calls)

    runner.cleanup_endpoint(plan, record)

    calls = cluster.calls[start:]
    delete = (
        "delete",
        "pod",
        name,
        "--namespace",
        NAMESPACE,
        "--ignore-not-found",
        "--wait=true",
        "--timeout=120s",
    )
    inventory = ("get", "pods", "--namespace", NAMESPACE, "--output", "json")
    assert calls.index(delete) < calls.index(inventory)
    assert record["cleanup_phase"] == "absent"
    assert record["absence_proven"] is True
    assert record["model_cache"]["removed"]["phase"] == "verified"
    assert cluster.pods == {}


# ─── The lifecycle ─────────────────────────────────────────────────


def test_cleanup_checks_the_cache_after_the_absence_proof_and_the_registry_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, plan, record = _triton(tmp_path, FakeModelCacheCluster())
    order: list[str] = []
    for method, value in (
        ("clear_model_cache_probe", None),
        ("prove_absence", {"ddb_absent": True, "kubernetes_counts": {}}),
        ("cleanup_model_repository", None),
        ("verify_model_cache_removed", None),
    ):
        monkeypatch.setattr(
            runner,
            method,
            lambda *args, method=method, value=value: order.append(method) or value,
        )

    runner.cleanup_endpoint(plan, record)

    assert order == [
        "clear_model_cache_probe",
        "prove_absence",
        "cleanup_model_repository",
        "verify_model_cache_removed",
    ]
    assert record["cleanup_phase"] == "absent"


def test_a_cache_left_behind_fails_the_cleanup_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = FakeModelCacheCluster()
    runner, plan, record = _triton(tmp_path, cluster)
    _clock(monkeypatch)
    cluster.volume.add(plan.name)

    with pytest.raises(ManagedInferenceValidationError, match="left its model cache"):
        runner.cleanup_endpoint(plan, record)

    attempt = record["cleanup_attempts"][-1]
    assert attempt["completed"] is False
    assert "left its model cache" in attempt["error"]
    # The endpoint itself was proven absent before the cache was checked.
    assert record["absence_proven"] is True
    # The aggregate cleanup's attempt fails the same way, without a new probe.
    created = len(cluster.created)
    with pytest.raises(ManagedInferenceValidationError, match="left its model cache"):
        runner.cleanup_endpoint(plan, record)
    assert len(cluster.created) == created
    assert len(record["cleanup_attempts"]) == 2


def test_the_presence_step_runs_after_the_invocation_and_before_the_restart_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, plan, record = _triton(tmp_path, FakeModelCacheCluster())
    order: list[str] = []
    for method in (
        "ensure_owned_endpoint",
        "wait_for_ddb_running",
        "wait_for_kubernetes_ready",
        "verify_backend_probes",
        "invoke",
        "verify_model_cache_present",
        "verify_no_container_restarts",
    ):
        monkeypatch.setattr(runner, method, lambda p, r, method=method: order.append(method))

    assert runner.run_endpoint(plan, record) is True

    assert order[-3:] == ["invoke", "verify_model_cache_present", "verify_no_container_restarts"]


def test_a_new_incarnation_starts_without_the_closed_ones_model_cache_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, plan, record = _triton(tmp_path, FakeModelCacheCluster())
    record.update(
        {
            "cleanup_phase": "absent",
            "model_cache": {"removed": {"phase": "verified", "present": []}},
        }
    )
    monkeypatch.setattr(
        runner, "prove_absence", lambda checkpoint: {"stable_absence_observations": 2}
    )

    runner._prepare_incarnation_for_resume(plan, record)

    assert record["incarnation"] == 2
    assert "model_cache" not in record


def test_the_summary_counts_model_cache_proofs_and_a_shortfall_names_them(
    tmp_path: Path,
) -> None:
    runner, _plan, record = _triton(tmp_path, FakeModelCacheCluster())
    assert runner.model_cache_summary() == {"present": 0, "removed": 0}
    record["model_cache"] = {"present": {"phase": "verified"}, "removed": {"phase": "left-behind"}}
    assert runner.model_cache_summary() == {"present": 1, "removed": 0}
    record["model_cache"]["removed"] = {"phase": "verified"}
    assert runner.model_cache_summary() == {"present": 1, "removed": 1}

    summary = {
        "validated_or_resumed": 6,
        "invocations": {"completed": 6},
        "restart_audits": {"required": 6, "clean": 6},
        "frameworks": {},
        "model_registry": {"uploaded": 1, "removed": 1},
        "model_cache": {"present": 0, "removed": 0},
        "mooncake_store": {"cold_tier_verified": 1, "reconfigure_rolled": 1},
        "structured_decisions": {"required": 1, "verified": 1},
        "decisions": {"required": 1, "verified": 1},
        "shared_proxy_autoscaling_verified": True,
        "all_endpoints_absent": True,
    }
    assert runner._contract_shortfalls(summary) == [
        "model cache presence checks: 0 of 1",
        "model cache removals: 0 of 1",
    ]


def test_corrupt_model_cache_evidence_is_refused(tmp_path: Path) -> None:
    runner, plan, record = _triton(tmp_path, FakeModelCacheCluster())
    record["model_cache"] = "corrupt"
    with pytest.raises(ManagedInferenceValidationError, match="model cache evidence is invalid"):
        runner.verify_model_cache_present(plan, record)


def test_only_this_lifecycles_recorded_outcome_is_kept(tmp_path: Path) -> None:
    runner, _plan, record = _triton(tmp_path, FakeModelCacheCluster())

    def item(lifecycle_id: str, **status: Any) -> dict[str, Any]:
        return {
            "lifecycle_id": lifecycle_id,
            "deletion_generation": "deletion-1",
            "region_status": {
                REGION: {
                    "lifecycle_id": lifecycle_id,
                    "deletion_generation": "deletion-1",
                    **status,
                }
            },
        }

    runner.observe_model_cache_cleanup(record, None)
    runner.observe_model_cache_cleanup(record, item("1" * 64, model_cache_cleanup="failed"))
    runner.observe_model_cache_cleanup(record, item(LIFECYCLE_ID))
    assert "model_cache" not in record
    runner.observe_model_cache_cleanup(record, item(LIFECYCLE_ID, model_cache_cleanup="succeeded"))
    assert record["model_cache"] == {"cleanup_outcome": "succeeded"}
    record["model_cache"] = "corrupt"
    runner.observe_model_cache_cleanup(record, item(LIFECYCLE_ID, model_cache_cleanup="failed"))
    assert record["model_cache"] == "corrupt"


def test_the_absence_proof_keeps_the_outcome_its_strong_read_shows(tmp_path: Path) -> None:
    cluster = FakeModelCacheCluster()
    runner, plan, record = _triton(tmp_path, cluster)
    runner.table.item = {
        **_owned_item(runner.settings, plan, runner.owner_nonce),
        "deletion_generation": "deletion-1",
        "region_status": {
            REGION: {
                "lifecycle_id": LIFECYCLE_ID,
                "deletion_generation": "deletion-1",
                "model_cache_cleanup": "succeeded",
            }
        },
    }

    absent, _ = runner.absence_snapshot(record)

    assert absent is False
    assert record["model_cache"]["cleanup_outcome"] == "succeeded"


@pytest.mark.parametrize(
    ("status", "summary"),
    [
        ({}, "phase unknown"),
        (
            {
                "phase": "Pending",
                "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unknown"}],
                "containerStatuses": [
                    "corrupt",
                    {"state": {"waiting": {"reason": "ImagePullBackOff"}}},
                ],
            },
            "phase Pending; unschedulable: Unknown; waiting: ImagePullBackOff",
        ),
        (
            {
                "phase": "Running",
                "conditions": [{"type": "PodScheduled", "status": "True"}],
                "containerStatuses": [{"state": {"running": {"startedAt": "now"}}}],
            },
            "phase Running",
        ),
    ],
)
def test_the_pod_summary_names_what_holds_or_ended_the_pod(
    status: dict[str, Any], summary: str
) -> None:
    assert model_cache_module._pod_summary(status) == summary
