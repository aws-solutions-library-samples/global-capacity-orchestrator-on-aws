"""The inference monitor removes a deleted endpoint's model cache from EFS: an
endpoint with an S3 model source leaves its weights in `/models/<name>` (and
its canary's in `/models/<name>-canary`) on the `efs-claim` volume, and once
the deleted endpoint's objects are gone the monitor runs the Job
`<name>-rmcache` (`rm -rf` as literal argv from the pinned AWS CLI image, as
the access point's owner, restricted), records how it ended in the Region
status, deletes it, and acknowledges only once the Job and its pods are gone.
Pinned here: the Job's shape and name bound, name validation and the
directories other endpoints use, no Job before the objects are gone or for an
endpoint that synced nothing or only leaves a Region, the strong read before
the create that fences a newer incarnation and a stale snapshot, a stale
lifecycle's Job, squatted names, the bounded failure path (a failed or overdue
Job, a refused create), request failures, and whole deletions through
`reconcile()`, with a monitor restart in the middle.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from kubernetes import client
from kubernetes.client.rest import ApiException

from gco.services import inference_monitor_cleanup as cleanup_module
from gco.services.inference_monitor import (
    AWS_CLI_IMAGE,
    MODEL_CACHE_CLAIM,
    MODEL_CACHE_CLEANUP_COMPONENT,
    MODEL_CACHE_CLEANUP_COMPONENT_LABEL,
    MODEL_CACHE_CLEANUP_DEADLINE_SECONDS,
    MODEL_CACHE_CLEANUP_FAILED,
    MODEL_CACHE_CLEANUP_GIVE_UP_SECONDS,
    MODEL_CACHE_CLEANUP_JOB_SUFFIX,
    MODEL_CACHE_CLEANUP_STATUS,
    MODEL_CACHE_CLEANUP_SUCCEEDED,
    MODEL_CACHE_MOUNT_DIR,
    InferenceMonitor,
    ModelCacheCleanup,
    ReconcileAuthority,
    ReconcileFencedError,
    ResourceCleanupResult,
    model_cache_cleanup_job_name,
)
from gco.services.inference_monitor_status import recorded_model_cache_cleanup
from gco.services.inference_store import ENDPOINT_NAME_MAX_LENGTH

NAMESPACE = "gco-inference"
REGION = "us-east-1"
NAME = "chat"
JOB = f"{NAME}-rmcache"
LIFECYCLE = "life-1"
DELETION = "delete-1"
SPEC = {"image": "vllm/vllm-openai:v0.11.0", "model_source": "s3://models-bucket/models/chat"}
DIRECTORIES = ("/models/chat", "/models/chat-canary")
LOGGER = "gco.services.inference_monitor"
BATCH_API = "gco.services.inference_monitor_cleanup.client.BatchV1Api"


def _record(**overrides: Any) -> dict[str, Any]:
    """A deleted endpoint's DynamoDB record, as the store returns it."""
    record: dict[str, Any] = {
        "endpoint_name": NAME,
        "lifecycle_id": LIFECYCLE,
        "desired_state": "deleted",
        "target_regions": [REGION],
        "cleanup_regions": [REGION],
        "region_generations": {REGION: "region-1"},
        "deletion_regions": [REGION],
        "deletion_generation": DELETION,
        "updated_at": "v1",
        "region_status": {},
        "spec": copy.deepcopy(SPEC),
        "namespace": NAMESPACE,
    }
    record.update(overrides)
    return record


def _status(**fields: Any) -> dict[str, Any]:
    """This Region's status for the record's lifecycle and deletion generation."""
    return {
        "state": "deleting",
        "lifecycle_id": LIFECYCLE,
        "deletion_generation": DELETION,
        **fields,
    }


class _Store:
    """One endpoint record: strong reads, conditional-enough status writes and the purge."""

    def __init__(self, record: dict[str, Any] | None) -> None:
        self.record = record
        self.writes: list[tuple[str, dict[str, Any], str | None]] = []
        self.strong_reads = 0
        self._version = 1

    def list_endpoints(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(self.record)] if self.record is not None else []

    def get_endpoint(self, name: str, *, consistent_read: bool = False) -> dict[str, Any] | None:
        assert consistent_read is True
        self.strong_reads += 1
        if self.record is None or self.record["endpoint_name"] != name:
            return None
        return copy.deepcopy(self.record)

    def update_region_status(
        self,
        name: str,
        region: str,
        state: str,
        replicas_ready: int = 0,
        replicas_desired: int = 0,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
        *,
        expected_lifecycle_id: str | None = None,
        expected_region_generation: str | None = None,
        expected_deletion_generation: str | None = None,
    ) -> bool:
        del replicas_ready, replicas_desired, expected_region_generation
        if self.record is None or self.record["lifecycle_id"] != expected_lifecycle_id:
            return False
        status: dict[str, Any] = {
            "state": state,
            "lifecycle_id": expected_lifecycle_id,
            "deletion_generation": expected_deletion_generation,
            **(extra or {}),
        }
        if error:
            status["error"] = error
        self.record["region_status"][region] = status
        self._version += 1
        self.record["updated_at"] = f"v{self._version}"
        self.writes.append((state, dict(extra or {}), error))
        return True

    def delete_endpoint(self, name: str, **conditions: Any) -> bool:
        assert self.record is not None and name == self.record["endpoint_name"]
        assert conditions["expected_updated_at"] == self.record["updated_at"]
        self.record = None
        return True


class _Jobs:
    """batch/v1 Jobs in one namespace: UIDs, resourceVersions, foreground deletion."""

    def __init__(self) -> None:
        self.jobs: dict[str, client.V1Job] = {}
        self.created: list[client.V1Job] = []
        self.deletes: list[client.V1DeleteOptions] = []
        self._version = 0

    def _bump(self, job: client.V1Job) -> None:
        self._version += 1
        job.metadata.resource_version = str(self._version)

    def read_namespaced_job(self, name: str, namespace: str, **kwargs: Any) -> client.V1Job:
        assert namespace == NAMESPACE and kwargs["_request_timeout"]
        if name not in self.jobs:
            raise ApiException(status=404)
        return copy.deepcopy(self.jobs[name])

    def create_namespaced_job(self, namespace: str, body: client.V1Job, **kwargs: Any) -> Any:
        assert namespace == NAMESPACE and kwargs["_request_timeout"]
        name = body.metadata.name
        if name in self.jobs:
            raise ApiException(status=409)
        job = copy.deepcopy(body)
        job.metadata.uid = f"uid-{len(self.created) + 1}"
        job.metadata.creation_timestamp = datetime.now(UTC)
        job.status = client.V1JobStatus()
        self._bump(job)
        self.jobs[name] = job
        self.created.append(copy.deepcopy(job))
        return copy.deepcopy(job)

    def delete_namespaced_job(
        self, name: str, namespace: str, *, body: client.V1DeleteOptions, **kwargs: Any
    ) -> Any:
        assert namespace == NAMESPACE and kwargs["_request_timeout"]
        if name not in self.jobs:
            raise ApiException(status=404)
        job = self.jobs[name]
        if (body.preconditions.uid, body.preconditions.resource_version) != (
            job.metadata.uid,
            job.metadata.resource_version,
        ):
            raise ApiException(status=409)
        self.deletes.append(body)
        job.metadata.deletion_timestamp = datetime.now(UTC)
        self._bump(job)
        return job

    def finish(self, condition_type: str, *, reason: str | None = None) -> None:
        job = self.jobs[JOB]
        job.status = client.V1JobStatus(
            conditions=[client.V1JobCondition(type=condition_type, status="True", reason=reason)]
        )
        self._bump(job)

    def collect(self) -> None:
        """The garbage collector finishes every foreground deletion."""
        self.jobs = {
            name: job for name, job in self.jobs.items() if job.metadata.deletion_timestamp is None
        }

    def put(self, job: client.V1Job) -> None:
        self.jobs[job.metadata.name] = job


def _monitor(store: Any | None = None) -> InferenceMonitor:
    with (
        patch("gco.services.inference_monitor.config.load_incluster_config"),
        patch("gco.services.inference_monitor.client.AppsV1Api"),
        patch("gco.services.inference_monitor.client.CoreV1Api") as core,
        patch("gco.services.inference_monitor.client.NetworkingV1Api"),
        patch("gco.services.inference_monitor.client.DiscoveryV1Api"),
    ):
        monitor = InferenceMonitor(
            cluster_id="gco-us-east-1",
            region=REGION,
            store=store if store is not None else _Store(_record()),
            namespace=NAMESPACE,
            reconcile_interval=5,
        )
    monitor.core_v1 = core.return_value
    monitor.core_v1.list_namespaced_pod.return_value = SimpleNamespace(items=[])
    return monitor


def _authority(**overrides: Any) -> ReconcileAuthority:
    values: dict[str, Any] = {
        "endpoint_name": NAME,
        "lifecycle_id": LIFECYCLE,
        "region_generation": "region-1",
        "leader_epoch": "epoch-a",
        "deletion_generation": DELETION,
        "deleting": True,
    }
    values.update(overrides)
    return ReconcileAuthority(**values)


def _authorized(store: Any | None = None, **authority: Any) -> InferenceMonitor:
    monitor = _monitor(store)
    monitor._active_authority = _authority(**authority)
    return monitor


def _job(
    *,
    labels: dict[str, str] | None = None,
    lifecycle: str = LIFECYCLE,
    conditions: list[client.V1JobCondition] | None = None,
    created: datetime | None = None,
) -> client.V1Job:
    return client.V1Job(
        metadata=client.V1ObjectMeta(
            name=JOB,
            namespace=NAMESPACE,
            uid="uid-job",
            resource_version="9",
            creation_timestamp=created or datetime.now(UTC),
            labels=(
                labels
                if labels is not None
                else {
                    "project": "gco",
                    "gco.io/type": "inference",
                    "gco.io/endpoint": NAME,
                    MODEL_CACHE_CLEANUP_COMPONENT_LABEL: MODEL_CACHE_CLEANUP_COMPONENT,
                }
            ),
            annotations={"gco.io/lifecycle-id": lifecycle},
        ),
        status=client.V1JobStatus(conditions=conditions),
    )


def _condition(condition_type: str, status: str = "True", reason: str | None = None) -> Any:
    return client.V1JobCondition(type=condition_type, status=status, reason=reason)


def _remove(
    monitor: InferenceMonitor,
    jobs: Any,
    *,
    record: dict[str, Any] | None = None,
    spec: dict[str, Any] | None = None,
    objects_absent: bool = True,
) -> ModelCacheCleanup:
    with patch(BATCH_API, return_value=jobs):
        return monitor._remove_model_cache(
            record if record is not None else _record(),
            NAMESPACE,
            copy.deepcopy(SPEC) if spec is None else spec,
            objects_absent=objects_absent,
        )


def _pods(*names: str) -> SimpleNamespace:
    return SimpleNamespace(items=[SimpleNamespace(metadata=SimpleNamespace(name=n)) for n in names])


# ─── The Job ────────────────────────────────────────────────────────


def test_the_job_name_of_the_longest_endpoint_name_fits_a_job_name() -> None:
    """A Job's pods carry its name as a label value: 63 characters at most."""
    assert ENDPOINT_NAME_MAX_LENGTH + len(MODEL_CACHE_CLEANUP_JOB_SUFFIX) == 63
    assert len(model_cache_cleanup_job_name("a" * ENDPOINT_NAME_MAX_LENGTH)) == 63
    assert model_cache_cleanup_job_name(NAME) == JOB


def test_the_job_removes_exactly_the_directories_as_literal_argv_restricted() -> None:
    monitor = _authorized()
    job = monitor._model_cache_cleanup_job(NAME, NAMESPACE, DIRECTORIES)

    body = client.ApiClient().sanitize_for_serialization(job)
    assert body["apiVersion"] == "batch/v1" and body["kind"] == "Job"
    assert body["metadata"]["name"] == JOB and body["metadata"]["namespace"] == NAMESPACE
    assert body["metadata"]["labels"] == {
        "project": "gco",
        "gco.io/type": "inference",
        "gco.io/endpoint": NAME,
        "gco.io/component": "model-cache-cleanup",
    }
    assert body["metadata"]["annotations"] == monitor._active_authority.annotations
    spec = body["spec"]
    assert (
        spec["backoffLimit"],
        spec["activeDeadlineSeconds"],
        spec["ttlSecondsAfterFinished"],
    ) == (
        2,
        MODEL_CACHE_CLEANUP_DEADLINE_SECONDS,
        3600,
    )
    # The pod joins none of the model pods' network rules.
    assert spec["template"]["metadata"]["labels"] == {
        "project": "gco",
        "gco.io/component": "model-cache-cleanup",
    }
    pod = spec["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    assert pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    assert "serviceAccountName" not in pod
    assert pod["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 1000,
        "runAsGroup": 1000,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert pod["volumes"] == [
        {"name": "model-storage", "persistentVolumeClaim": {"claimName": "efs-claim"}}
    ]
    (container,) = pod["containers"]
    assert container["image"] == AWS_CLI_IMAGE
    assert container["command"] == ["rm"]
    assert container["args"] == ["-rf", "--", "/models/chat", "/models/chat-canary"]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert container["resources"] == {
        "requests": {"cpu": "50m", "memory": "64Mi"},
        "limits": {"cpu": "500m", "memory": "128Mi"},
    }
    assert container["volumeMounts"] == [{"name": "model-storage", "mountPath": "/models"}]


def test_the_directories_are_the_ones_model_sync_writes_for_the_endpoint_and_its_canary() -> None:
    """The Deployment and its canary sync into the directories the Job removes."""
    monitor = _monitor()
    monitor._get_deployment = MagicMock(return_value=None)  # type: ignore[method-assign]
    monitor._create_service = MagicMock()  # type: ignore[method-assign]
    monitor._create_deployment(NAME, NAMESPACE, copy.deepcopy(SPEC))
    monitor._reconcile_canary(
        NAME, NAMESPACE, copy.deepcopy(SPEC), {"image": "vllm/vllm-openai:v0.12.0"}, {}
    )

    synced = []
    for call in monitor.apps_v1.create_namespaced_deployment.call_args_list:
        pod = call.args[1].spec.template.spec
        (sync,) = pod.init_containers
        assert sync.name == "model-sync" and sync.image == AWS_CLI_IMAGE
        assert [mount.mount_path for mount in sync.volume_mounts] == [MODEL_CACHE_MOUNT_DIR]
        claims = {
            v.persistent_volume_claim.claim_name for v in pod.volumes if v.persistent_volume_claim
        }
        assert claims == {MODEL_CACHE_CLAIM}
        synced.append(sync.args[3])
    assert tuple(synced) == DIRECTORIES
    assert cleanup_module._model_cache_directories(NAME, ()) == DIRECTORIES


@pytest.mark.parametrize(
    "directories",
    [
        (),
        ("/models",),
        ("/models/",),
        ("/models/..",),
        ("/models/../etc",),
        ("/models/chat/",),
        ("/models/chat/weights",),
        ("/models/Chat",),
        ("/models/-chat",),
        ("/models/chat-",),
        ("/etc/chat",),
        ("/models/chat", "/models/chat canary"),
    ],
)
def test_the_job_refuses_anything_but_endpoint_named_entries_of_the_volume(
    directories: tuple[str, ...],
) -> None:
    with pytest.raises(ValueError, match="refusing to remove"):
        _authorized()._model_cache_cleanup_job(NAME, NAMESPACE, directories)


@pytest.mark.parametrize(
    "name", ["", "Chat", "chat_1", "chat.v1", "-chat", "chat-", "../chat", "a/b", "a" * 56]
)
def test_an_invalid_endpoint_name_has_no_directories(name: str) -> None:
    with pytest.raises(ValueError, match="Invalid endpoint name"):
        cleanup_module._model_cache_directories(name, ())


@pytest.mark.parametrize(
    ("name", "others", "expected"),
    [
        (NAME, (), DIRECTORIES),
        (NAME, (NAME, "other", "other-canary"), DIRECTORIES),
        # An endpoint named <name>-canary from before deploys refused one.
        (NAME, ("chat-canary",), ("/models/chat",)),
        # The canary directory of llama, the endpoint it extends.
        ("llama-canary", ("llama",), ("/models/llama-canary-canary",)),
        ("llama-canary", ("llama", "llama-canary-canary"), ()),
    ],
)
def test_directories_another_endpoint_syncs_into_are_left_alone(
    name: str, others: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    assert cleanup_module._model_cache_directories(name, others) == expected


# ─── When there is nothing to remove ────────────────────────────────


@pytest.mark.parametrize(
    "spec",
    [
        None,
        {},
        {"model_path": "/models/shared"},
        {"model_source": "Qwen/Qwen2.5-0.5B-Instruct"},
        {"model_source": 3},
    ],
)
def test_an_endpoint_that_synced_nothing_runs_no_job(spec: dict[str, Any] | None) -> None:
    with patch(BATCH_API) as batch:
        result = _authorized()._remove_model_cache(
            _record(spec=spec), NAMESPACE, spec, objects_absent=True
        )
    assert result == ModelCacheCleanup()
    batch.assert_not_called()


@pytest.mark.parametrize(
    "authority",
    [
        None,
        # Leaving a Region keeps the cache there until the endpoint is deleted.
        _authority(deleting=False, deletion_generation=None, region_removed=True),
    ],
    ids=["no-authority", "region-removed"],
)
def test_only_a_deletion_removes_the_cache(authority: ReconcileAuthority | None) -> None:
    monitor = _monitor()
    monitor._active_authority = authority
    jobs = MagicMock()
    assert _remove(monitor, jobs) == ModelCacheCleanup()
    assert jobs.mock_calls == []


def test_an_invalid_endpoint_name_leaves_the_cache_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    jobs = MagicMock()
    with caplog.at_level("WARNING", logger=LOGGER):
        result = _remove(_authorized(endpoint_name="Bad_Name"), jobs)
    assert result == ModelCacheCleanup()
    assert jobs.mock_calls == []
    assert "'Bad_Name' has an invalid name; its model cache is left on EFS" in caplog.text


def test_no_job_when_other_endpoints_use_every_directory() -> None:
    monitor = _authorized(endpoint_name="llama-canary")
    monitor._endpoint_names = frozenset({"llama", "llama-canary", "llama-canary-canary"})
    jobs = MagicMock()
    assert _remove(monitor, jobs) == ModelCacheCleanup()
    assert jobs.mock_calls == []


def test_no_job_while_an_object_of_the_endpoint_remains() -> None:
    store = _Store(_record())
    jobs = _Jobs()
    assert _remove(_authorized(store), jobs, objects_absent=False) == ModelCacheCleanup()
    assert jobs.created == [] and store.strong_reads == 0


# ─── Starting the Job ───────────────────────────────────────────────


def test_the_job_starts_once_the_objects_are_gone_under_strong_authority(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _Store(_record())
    monitor = _authorized(store)
    jobs = _Jobs()
    with caplog.at_level("INFO", logger=LOGGER):
        result = _remove(monitor, jobs)

    assert result == ModelCacheCleanup(
        cleanup=ResourceCleanupResult(pending=(f"job/{JOB}",), resources_found=True)
    )
    (created,) = jobs.created
    assert created.spec.template.spec.containers[0].args == ["-rf", "--", *DIRECTORIES]
    # The pre-create read, the mutation check before the create and the
    # post-create confirmation are all strong reads.
    assert store.strong_reads == 3
    assert "Started Job gco-inference/chat-rmcache" in caplog.text


@pytest.mark.parametrize(
    "latest",
    [
        None,
        _record(lifecycle_id="life-2"),
        _record(desired_state="running"),
        _record(deletion_generation="delete-2"),
    ],
    ids=["purged", "newer-lifecycle", "not-deleted", "other-deletion"],
)
def test_a_strong_read_of_another_incarnation_fences_the_create(
    latest: dict[str, Any] | None,
) -> None:
    store = _Store(latest)
    jobs = _Jobs()
    with pytest.raises(ReconcileFencedError, match="before the model cache cleanup"):
        _remove(_authorized(store), jobs)
    assert jobs.created == []


def test_a_strong_read_that_already_records_the_outcome_runs_no_job_again() -> None:
    """The scan's snapshot predates the write that recorded how the Job ended."""
    store = _Store(_record(region_status={REGION: _status(model_cache_cleanup="succeeded")}))
    monitor = _authorized(store)
    monitor.core_v1.list_namespaced_pod.return_value = _pods("chat-rmcache-x1")
    jobs = _Jobs()
    result = _remove(monitor, jobs)
    assert result == ModelCacheCleanup(
        cleanup=ResourceCleanupResult(pending=("pod/chat-rmcache-x1",), resources_found=True),
        outcome=MODEL_CACHE_CLEANUP_SUCCEEDED,
    )
    assert jobs.created == []
    monitor.core_v1.list_namespaced_pod.assert_called_once_with(
        NAMESPACE,
        label_selector="batch.kubernetes.io/job-name=chat-rmcache",
        _request_timeout=monitor._k8s_timeout,
    )


def test_a_strong_read_of_an_acknowledged_deletion_runs_no_job() -> None:
    """Acknowledged before the upgrade: the purge may follow at any time."""
    status = _status(state="deleted", absence_observations=2)
    store = _Store(_record(region_status={REGION: status}))
    jobs = _Jobs()
    assert _remove(_authorized(store), jobs) == ModelCacheCleanup()
    assert jobs.created == []


def test_a_failed_strong_read_creates_nothing() -> None:
    store = MagicMock()
    store.get_endpoint.side_effect = RuntimeError("throttled")
    jobs = _Jobs()
    result = _remove(_authorized(store), jobs)
    assert result == ModelCacheCleanup(
        cleanup=ResourceCleanupResult(errors=("read endpoint chat failed",))
    )
    assert jobs.created == []


def test_a_create_that_loses_a_race_waits_for_the_other_writers_job() -> None:
    jobs = MagicMock()
    jobs.read_namespaced_job.side_effect = ApiException(status=404)
    jobs.create_namespaced_job.side_effect = ApiException(status=409)
    assert _remove(_authorized(), jobs) == ModelCacheCleanup(
        cleanup=ResourceCleanupResult(pending=(f"job/{JOB}",), resources_found=True)
    )


@pytest.mark.parametrize("status", [400, 403, 422])
def test_a_refused_create_gives_the_removal_up_with_a_warning(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    jobs = MagicMock()
    jobs.read_namespaced_job.side_effect = ApiException(status=404)
    jobs.create_namespaced_job.side_effect = ApiException(status=status)
    with caplog.at_level("WARNING", logger=LOGGER):
        result = _remove(_authorized(), jobs)
    assert result == ModelCacheCleanup(outcome=MODEL_CACHE_CLEANUP_FAILED)
    assert f"(status {status}); the model cache /models/chat, /models/chat-canary" in caplog.text


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (ApiException(status=503), "create job chat-rmcache failed (status 503)"),
        (RuntimeError("connection reset"), "create job chat-rmcache failed"),
    ],
)
def test_a_create_that_may_succeed_later_is_retried(error: Exception, message: str) -> None:
    jobs = MagicMock()
    jobs.read_namespaced_job.side_effect = ApiException(status=404)
    jobs.create_namespaced_job.side_effect = error
    assert _remove(_authorized(), jobs) == ModelCacheCleanup(
        cleanup=ResourceCleanupResult(errors=(message,))
    )


def test_a_job_created_as_authority_changes_is_deleted_by_its_uid() -> None:
    store = _Store(_record())
    monitor = _authorized(store)
    jobs = _Jobs()
    reads = 0

    def get_endpoint(name: str, *, consistent_read: bool = False) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        # Purged and redeployed between the create and its confirmation.
        return _record() if reads <= 2 else _record(lifecycle_id="life-2", desired_state="running")

    store.get_endpoint = get_endpoint  # type: ignore[method-assign]
    with pytest.raises(ReconcileFencedError):
        _remove(monitor, jobs)
    (delete,) = jobs.deletes
    assert delete.preconditions.uid == "uid-1"
    assert delete.propagation_policy == "Foreground"


# ─── Following the Job ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "conditions",
    [None, [], [_condition("Failed", status="False")], [_condition("FailureTarget")]],
)
def test_a_running_job_keeps_the_cleanup_pending(conditions: list[Any] | None) -> None:
    jobs = _Jobs()
    jobs.put(_job(conditions=conditions))
    assert _remove(_authorized(), jobs) == ModelCacheCleanup(
        cleanup=ResourceCleanupResult(pending=(f"job/{JOB}",), resources_found=True)
    )
    assert jobs.deletes == []


def test_a_completed_job_is_kept_until_its_outcome_is_recorded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    jobs = _Jobs()
    jobs.put(_job(conditions=[_condition("Complete")]))
    with caplog.at_level("INFO", logger=LOGGER):
        result = _remove(_authorized(), jobs)
    assert result == ModelCacheCleanup(
        cleanup=ResourceCleanupResult(pending=(f"job/{JOB}",), resources_found=True),
        outcome=MODEL_CACHE_CLEANUP_SUCCEEDED,
    )
    assert jobs.deletes == []
    assert "Job chat-rmcache removed the model cache /models/chat, /models/chat-canary" in (
        caplog.text
    )


@pytest.mark.parametrize(
    ("reason", "logged"),
    [("BackoffLimitExceeded", "BackoffLimitExceeded"), (None, "no reason given")],
)
def test_a_failed_job_is_not_run_again_and_names_what_is_left(
    reason: str | None, logged: str, caplog: pytest.LogCaptureFixture
) -> None:
    jobs = _Jobs()
    jobs.put(_job(conditions=[_condition("Failed", reason=reason)]))
    with caplog.at_level("WARNING", logger=LOGGER):
        result = _remove(_authorized(), jobs)
    assert result.outcome == MODEL_CACHE_CLEANUP_FAILED
    assert f"Job chat-rmcache failed ({logged}); the model cache /models/chat" in caplog.text


@pytest.mark.parametrize("aware", [True, False])
def test_a_job_that_never_finishes_counts_as_failed(
    aware: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """One held suspended, say: the Job controller's own deadline never runs."""
    created = datetime.now(UTC) - timedelta(seconds=MODEL_CACHE_CLEANUP_GIVE_UP_SECONDS + 1)
    jobs = _Jobs()
    jobs.put(_job(created=created if aware else created.replace(tzinfo=None)))
    with caplog.at_level("WARNING", logger=LOGGER):
        result = _remove(_authorized(), jobs)
    assert result.outcome == MODEL_CACHE_CLEANUP_FAILED
    assert result.cleanup.pending == (f"job/{JOB}",)
    assert f"has not finished {MODEL_CACHE_CLEANUP_GIVE_UP_SECONDS} seconds" in caplog.text


def test_a_job_without_a_creation_time_is_followed_to_its_end() -> None:
    job = _job()
    job.metadata.creation_timestamp = None
    jobs = _Jobs()
    jobs.put(job)
    assert _remove(_authorized(), jobs).outcome is None


def test_once_recorded_the_job_is_deleted_by_uid_and_waited_for() -> None:
    record = _record(region_status={REGION: _status(model_cache_cleanup="failed")})
    monitor = _authorized(_Store(record))
    jobs = _Jobs()
    jobs.put(_job(conditions=[_condition("Failed")]))

    result = _remove(monitor, jobs, record=record)
    assert result == ModelCacheCleanup(
        cleanup=ResourceCleanupResult(pending=(f"job/{JOB}",), resources_found=True),
        outcome=MODEL_CACHE_CLEANUP_FAILED,
    )
    (delete,) = jobs.deletes
    assert delete.propagation_policy == "Foreground"
    assert (delete.preconditions.uid, delete.preconditions.resource_version) == ("uid-job", "9")

    # The garbage collector removes the pods, then the Job.
    jobs.collect()
    monitor.core_v1.list_namespaced_pod.return_value = _pods("chat-rmcache-x1")
    assert _remove(monitor, jobs, record=record).cleanup.pending == ("pod/chat-rmcache-x1",)
    monitor.core_v1.list_namespaced_pod.return_value = _pods()
    assert _remove(monitor, jobs, record=record) == ModelCacheCleanup(
        outcome=MODEL_CACHE_CLEANUP_FAILED
    )
    assert jobs.created == []


def test_a_recorded_outcome_also_deletes_a_job_that_still_runs() -> None:
    """A second run after a lost status write: the first one already ended."""
    record = _record(region_status={REGION: _status(model_cache_cleanup="succeeded")})
    jobs = _Jobs()
    jobs.put(_job())
    result = _remove(_authorized(_Store(record)), jobs, record=record)
    assert result.cleanup.pending == (f"job/{JOB}",)
    assert len(jobs.deletes) == 1


@pytest.mark.parametrize(
    ("delete_error", "read_back", "expected"),
    [
        (
            ApiException(status=404),
            ApiException(status=404),
            ResourceCleanupResult(resources_found=True),
        ),
        (
            ApiException(status=500),
            ApiException(status=404),
            ResourceCleanupResult(
                errors=("delete job chat-rmcache failed (status 500)",), resources_found=True
            ),
        ),
        (
            RuntimeError("reset"),
            _job(),
            ResourceCleanupResult(
                pending=(f"job/{JOB}",),
                errors=("delete job chat-rmcache failed",),
                resources_found=True,
            ),
        ),
        (
            None,
            ApiException(status=500),
            ResourceCleanupResult(
                errors=("read job chat-rmcache failed (status 500)",), resources_found=True
            ),
        ),
        (
            None,
            RuntimeError("reset"),
            ResourceCleanupResult(errors=("read job chat-rmcache failed",), resources_found=True),
        ),
    ],
)
def test_delete_and_read_back_failures_keep_the_cleanup_incomplete(
    delete_error: Exception | None, read_back: Any, expected: ResourceCleanupResult
) -> None:
    record = _record(region_status={REGION: _status(model_cache_cleanup="succeeded")})
    jobs = MagicMock()
    reads = [_job(), read_back]

    def read(*_args: Any, **_kwargs: Any) -> Any:
        value = reads.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    jobs.read_namespaced_job.side_effect = read
    jobs.delete_namespaced_job.side_effect = delete_error
    result = _remove(_authorized(_Store(record)), jobs, record=record)
    assert result == ModelCacheCleanup(cleanup=expected, outcome=MODEL_CACHE_CLEANUP_SUCCEEDED)


def test_a_failed_pod_list_keeps_the_cleanup_incomplete() -> None:
    record = _record(region_status={REGION: _status(model_cache_cleanup="succeeded")})
    monitor = _authorized(_Store(record))
    monitor.core_v1.list_namespaced_pod.side_effect = ApiException(status=500)
    result = _remove(monitor, _Jobs(), record=record)
    assert result.cleanup.errors == ("list pod chat-rmcache failed (status 500)",)
    assert result.outcome == MODEL_CACHE_CLEANUP_SUCCEEDED


def test_a_stale_lifecycles_job_is_deleted_before_this_lifecycles_runs() -> None:
    store = _Store(_record())
    monitor = _authorized(store)
    jobs = _Jobs()
    jobs.put(_job(lifecycle="life-0"))

    result = _remove(monitor, jobs)
    assert result.cleanup.pending == (f"job/{JOB}:stale",)
    assert len(jobs.deletes) == 1 and jobs.created == []

    jobs.collect()
    assert _remove(monitor, jobs).cleanup.pending == (f"job/{JOB}",)
    (created,) = jobs.created
    assert created.metadata.annotations["gco.io/lifecycle-id"] == LIFECYCLE


@pytest.mark.parametrize(
    "labels",
    [
        {"project": "gco", "gco.io/type": "inference", "gco.io/endpoint": "other"},
        {
            "project": "gco",
            "gco.io/type": "inference",
            "gco.io/endpoint": NAME,
            MODEL_CACHE_CLEANUP_COMPONENT_LABEL: "other",
        },
        {"gco.io/endpoint": NAME, MODEL_CACHE_CLEANUP_COMPONENT_LABEL: "model-cache-cleanup"},
        {},
    ],
    ids=["other-endpoint", "other-component", "no-provenance", "unlabelled"],
)
@pytest.mark.parametrize("recorded", [None, MODEL_CACHE_CLEANUP_SUCCEEDED])
def test_a_job_squatting_the_name_is_left_alone_and_the_cache_given_up(
    labels: dict[str, str], recorded: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    status = {} if recorded is None else {REGION: _status(model_cache_cleanup=recorded)}
    record = _record(region_status=status)
    jobs = _Jobs()
    jobs.put(_job(labels=labels))
    with caplog.at_level("WARNING", logger=LOGGER):
        result = _remove(_authorized(_Store(record)), jobs, record=record)
    assert result == ModelCacheCleanup(outcome=recorded or MODEL_CACHE_CLEANUP_FAILED)
    assert jobs.deletes == [] and jobs.created == []
    assert ("is not the model cache cleanup of endpoint chat" in caplog.text) is (recorded is None)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (ApiException(status=500), "read job chat-rmcache failed (status 500)"),
        (RuntimeError("reset"), "read job chat-rmcache failed"),
    ],
)
def test_a_failed_job_read_keeps_the_recorded_outcome(error: Exception, message: str) -> None:
    record = _record(region_status={REGION: _status(model_cache_cleanup="succeeded")})
    jobs = MagicMock()
    jobs.read_namespaced_job.side_effect = error
    assert _remove(_authorized(_Store(record)), jobs, record=record) == ModelCacheCleanup(
        cleanup=ResourceCleanupResult(errors=(message,)), outcome=MODEL_CACHE_CLEANUP_SUCCEEDED
    )


# ─── The recorded outcome ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ({REGION: _status(model_cache_cleanup="succeeded")}, "succeeded"),
        ({REGION: _status(model_cache_cleanup="failed")}, "failed"),
        ({REGION: _status(model_cache_cleanup="unknown")}, None),
        ({REGION: _status()}, None),
        ({REGION: {**_status(model_cache_cleanup="succeeded"), "lifecycle_id": "life-0"}}, None),
        ({REGION: {**_status(model_cache_cleanup="succeeded"), "deletion_generation": None}}, None),
        ({"eu-west-1": _status(model_cache_cleanup="succeeded")}, None),
        ({REGION: "deleted"}, None),
        ("corrupt", None),
    ],
)
def test_only_this_deletions_own_outcome_counts(statuses: Any, expected: str | None) -> None:
    assert recorded_model_cache_cleanup(_record(region_status=statuses), REGION) == expected


def test_the_observation_carries_the_outcome() -> None:
    store = MagicMock()
    store.update_region_status.return_value = True
    monitor = _monitor(store)
    monitor._record_cleanup_observation(
        _record(), ResourceCleanupResult(), model_cache_cleanup=MODEL_CACHE_CLEANUP_SUCCEEDED
    )
    assert store.update_region_status.call_args.kwargs["extra"] == {
        "absence_observations": 1,
        MODEL_CACHE_CLEANUP_STATUS: "succeeded",
    }


# ─── Whole deletions ────────────────────────────────────────────────


class _Deletion:
    """One deleted endpoint driven pass by pass through ``reconcile()``."""

    def __init__(self, store: _Store, jobs: _Jobs) -> None:
        self.store = store
        self.jobs = jobs
        self.objects_absent = True
        self.monitor = self.new_leader()

    def new_leader(self) -> InferenceMonitor:
        """A restarted monitor, or another replica that took the Lease over."""
        monitor = _monitor(self.store)
        monitor._delete_resources = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda *_args, **_kwargs: (
                ResourceCleanupResult()
                if self.objects_absent
                else ResourceCleanupResult(pending=("pod/chat-abc",), resources_found=True)
            )
        )
        self.monitor = monitor
        return monitor

    async def run(self) -> list[dict[str, Any]]:
        with patch(BATCH_API, return_value=self.jobs):
            return await self.monitor.reconcile()

    def status(self) -> dict[str, Any]:
        assert self.store.record is not None
        return self.store.record["region_status"][REGION]


@pytest.mark.asyncio
async def test_a_deletion_removes_the_cache_then_deletes_the_job_then_acknowledges() -> None:
    deletion = _Deletion(_Store(_record()), _Jobs())

    deletion.objects_absent = False
    await deletion.run()
    assert deletion.jobs.created == []
    assert deletion.status()["absence_observations"] == 0

    deletion.objects_absent = True
    await deletion.run()
    assert [job.metadata.name for job in deletion.jobs.created] == [JOB]
    assert deletion.status() == _status(absence_observations=0)

    await deletion.run()  # Still running.
    deletion.jobs.finish("Complete")
    await deletion.run()  # Ended: recorded, kept.
    assert deletion.status()[MODEL_CACHE_CLEANUP_STATUS] == "succeeded"
    assert deletion.jobs.deletes == []

    await deletion.run()  # Deleted in the foreground: still there.
    assert len(deletion.jobs.deletes) == 1
    assert deletion.status()["absence_observations"] == 0

    deletion.jobs.collect()
    await deletion.run()
    assert deletion.status() == _status(absence_observations=1, model_cache_cleanup="succeeded")
    actions = await deletion.run()
    assert actions[-1] == {"action": "purge", "endpoint": NAME}
    assert deletion.store.record is None
    assert len(deletion.jobs.created) == 1


@pytest.mark.asyncio
async def test_a_failed_job_ends_the_deletion_after_its_bounded_retries() -> None:
    deletion = _Deletion(_Store(_record()), _Jobs())
    await deletion.run()
    deletion.jobs.finish("Failed", reason="DeadlineExceeded")
    await deletion.run()
    assert deletion.status()[MODEL_CACHE_CLEANUP_STATUS] == "failed"
    await deletion.run()
    deletion.jobs.collect()
    await deletion.run()
    actions = await deletion.run()
    assert actions[-1] == {"action": "purge", "endpoint": NAME}
    assert len(deletion.jobs.created) == 1


@pytest.mark.asyncio
async def test_a_restart_while_the_job_runs_follows_the_same_job() -> None:
    deletion = _Deletion(_Store(_record()), _Jobs())
    await deletion.run()
    deletion.new_leader()
    await deletion.run()
    deletion.jobs.finish("Complete")
    deletion.new_leader()
    await deletion.run()
    assert deletion.status()[MODEL_CACHE_CLEANUP_STATUS] == "succeeded"
    assert len(deletion.jobs.created) == 1


@pytest.mark.asyncio
async def test_a_restart_after_the_outcome_is_recorded_deletes_the_job_without_rerunning() -> None:
    deletion = _Deletion(_Store(_record()), _Jobs())
    await deletion.run()
    deletion.jobs.finish("Complete")
    await deletion.run()
    deletion.new_leader()
    await deletion.run()
    deletion.jobs.collect()
    deletion.new_leader()
    await deletion.run()
    actions = await deletion.run()
    assert actions[-1] == {"action": "purge", "endpoint": NAME}
    assert len(deletion.jobs.created) == 1 and len(deletion.jobs.deletes) == 1


@pytest.mark.asyncio
async def test_a_region_removal_leaves_the_cache_and_runs_no_job() -> None:
    record = _record(
        desired_state="running",
        target_regions=["eu-west-1"],
        cleanup_regions=[REGION, "eu-west-1"],
        region_generations={REGION: "region-2", "eu-west-1": "region-1"},
        deletion_regions=None,
        deletion_generation=None,
    )
    deletion = _Deletion(_Store(record), _Jobs())
    await deletion.run()
    await deletion.run()
    assert deletion.jobs.created == []
    assert MODEL_CACHE_CLEANUP_STATUS not in deletion.status()


def test_the_monitor_gives_up_only_after_the_job_controllers_own_deadline() -> None:
    """A Job the controller runs fails by its deadline first, naming why."""
    assert MODEL_CACHE_CLEANUP_GIVE_UP_SECONDS > MODEL_CACHE_CLEANUP_DEADLINE_SECONDS
