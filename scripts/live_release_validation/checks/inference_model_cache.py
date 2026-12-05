"""The live inference matrix's proof that a deleted endpoint's model cache leaves EFS.

The Triton leg deploys with an S3 ``--model-source``, so the ``model-sync``
init container of each of its pods copies the model repository into
``/models/<endpoint>`` on the ``efs-claim`` volume of the inference namespace
(a canary's pods into ``/models/<endpoint>-canary``). Once a deleted endpoint's
objects are gone, the inference monitor runs the Job ``<endpoint>-rmcache``
that removes both directories, records how it ended in the Region status
(``model_cache_cleanup``) and acknowledges the deletion only after the Job and
its pods are gone. A Job that fails does not hold the deletion up: the monitor
records ``failed``, logs a warning and lets the record be purged, so the
matrix's absence proof passes either way. Two steps close that gap:

* ``verify_model_cache_present``, a step after the invocation, requires
  ``/models/<endpoint>`` on the volume while the endpoint serves, so the second
  step cannot pass on a cache that was never written where the Job removes it.
* ``verify_model_cache_removed``, which ``cleanup_endpoint`` runs after the
  absence proof (the record is purged, so the Job has ended), requires neither
  directory on the volume. A cache left behind fails the cleanup with the
  Region, the endpoint, the directories seen and the ``model_cache_cleanup``
  the absence proof last read before the purge, and fails every later cleanup
  attempt of the incarnation too, so a resumed run cannot turn it into a pass.

The verdict is the volume, not ``model_cache_cleanup``: that field exists only
between the Job's end and the purge, a few monitor passes, and whether one of
the absence proof's reads lands in that window is a matter of timing.

Each step lists the volume from a short-lived pod, ``<endpoint>-cache-probe``
in the inference namespace: ``ls -1A /models`` from the pinned AWS CLI image
``model-sync`` already pulls, with ``efs-claim`` mounted read-only, as the
access point's owner, without a service account token, privilege escalation,
capabilities or a writable root filesystem. The pod is recorded in the
checkpoint before it is created and deleted, until it is gone, once read. The
endpoint's Kubernetes inventory counts it, so the absence proof covers it, and
a probe pod an interrupted attempt left is deleted before the absence proof and
before the next probe, only if it carries this run's labels.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from gco.services.inference_monitor_cleanup import MODEL_CACHE_OWNER_ID
from gco.services.inference_monitor_deployments import (
    AWS_CLI_IMAGE,
    MODEL_CACHE_CLAIM,
    MODEL_CACHE_MOUNT_DIR,
)
from gco.services.inference_monitor_status import recorded_model_cache_cleanup

from ..constants import _PATH_JOB_LABEL, _RUN_JOB_LABEL
from .inference_commands import EndpointPlan
from .inference_common import ManagedInferenceValidationError
from .jobs import _run_token

#: The probe pod is named after the endpoint, so its inventory counts the pod.
MODEL_CACHE_PROBE_SUFFIX = "-cache-probe"
#: How long a probe pod may take to be scheduled (a node may be provisioned for
#: it), pull the image, mount the volume and list it. Also the pod's
#: ``activeDeadlineSeconds``, which stops a probe a dead harness left running.
MODEL_CACHE_PROBE_TIMEOUT_SECONDS = 600
#: The run's path label value on the probe pod.
MODEL_CACHE_PROBE_PATH = "model-cache"
_PROBE_CONTAINER = "list-model-cache"
_PROBE_VOLUME = "model-storage"
_OUTPUT_LIMIT = 1_000
_SUMMARY_LIMIT = 300


def model_cache_probe_pod_name(endpoint_name: str) -> str:
    """The name of the pod that lists ``endpoint_name``'s model cache."""
    return f"{endpoint_name}{MODEL_CACHE_PROBE_SUFFIX}"


def model_cache_entries(endpoint_name: str) -> tuple[str, str]:
    """The entries of the volume the monitor's cleanup Job removes for ``endpoint_name``.

    ``<name>`` holds the cache of the endpoint's own pods and ``<name>-canary``
    its canary's (``gco.services.inference_monitor_cleanup``).
    """
    return (endpoint_name, f"{endpoint_name}-canary")


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _verified(evidence: Any) -> bool:
    return isinstance(evidence, dict) and evidence.get("phase") == "verified"


def _pod_summary(status: dict[str, Any]) -> str:
    """The probe pod's phase and what holds or ended it, as one bounded line."""
    details = [f"phase {status.get('phase') or 'unknown'}"]
    for condition in _items(status.get("conditions")):
        entry = _mapping(condition)
        if entry.get("type") == "PodScheduled" and entry.get("status") == "False":
            details.append(f"unschedulable: {entry.get('message') or entry.get('reason')}")
    for container in _items(status.get("containerStatuses")):
        state = _mapping(_mapping(container).get("state"))
        waiting = _mapping(state.get("waiting"))
        terminated = _mapping(state.get("terminated"))
        if waiting:
            details.append(f"waiting: {waiting.get('reason')}")
        if terminated:
            details.append(f"exit code {terminated.get('exitCode')} ({terminated.get('reason')})")
    return "; ".join(details)[:_SUMMARY_LIMIT]


class InferenceModelCacheMixin:
    """Mixin for the model cache steps of an endpoint served from an S3 model source."""

    settings: Any
    kubectl: Any
    records: list[dict[str, Any]]

    def _persist(self) -> None:  # pragma: no cover - implemented by lifecycle
        raise NotImplementedError

    def _record_failure(
        self, record: dict[str, Any], stage: str, exc: BaseException
    ) -> None:  # pragma: no cover - implemented by lifecycle
        raise NotImplementedError

    # Supplied by the inventory mixin; an annotation only, as in the scenario mixin.
    _kubectl_json: Callable[..., Any | None]

    def verify_model_cache_present(self, plan: EndpointPlan, record: dict[str, Any]) -> None:
        """Require ``/models/<endpoint>`` on the volume while an S3-sourced endpoint serves.

        A step after the invocation. It only reads the volume, so a resume may
        repeat it; once verified it is skipped.
        """
        state = self._model_cache_state(plan, record)
        if state is None or _verified(state.get("present")):
            return
        entries = self._list_model_cache(plan, record, state, step="present")
        directory = f"{MODEL_CACHE_MOUNT_DIR}/{plan.name}"
        found = plan.name in entries
        state["present"] = {"phase": "verified" if found else "missing", "directory": directory}
        self._persist()
        self.clear_model_cache_probe(record)
        if not found:
            raise ManagedInferenceValidationError(
                f"managed inference endpoint {plan.name} in {self.settings.selected_region} "
                f"is serving, but its model cache {directory} is not on the "
                f"{MODEL_CACHE_CLAIM} volume"
            )

    def verify_model_cache_removed(self, plan: EndpointPlan, record: dict[str, Any]) -> None:
        """Require a deleted S3-sourced endpoint's model cache gone from the volume.

        ``cleanup_endpoint`` calls it once the absence proof passed: the
        endpoint's record is purged, which this Region's acknowledgement, and
        so the end of the monitor's cleanup Job, precedes. An incarnation in
        which no endpoint was ever seen has no cache to check. The verdict is
        checkpointed: a verified removal is not probed again, and a cache seen
        left behind fails every later cleanup attempt with the same message.
        Such a cleanup never completes, so no new incarnation replaces this
        evidence and a resumed run cannot turn the verdict into a pass.
        """
        state = self._model_cache_state(plan, record)
        if state is None or not record.get("lifecycle_id"):
            return
        verdict = _mapping(state.get("removed"))
        if verdict.get("phase") not in ("verified", "left-behind"):
            entries = self._list_model_cache(plan, record, state, step="removed")
            present = [
                f"{MODEL_CACHE_MOUNT_DIR}/{entry}"
                for entry in model_cache_entries(plan.name)
                if entry in entries
            ]
            outcome = state.get("cleanup_outcome")
            verdict = {
                "phase": "left-behind" if present else "verified",
                "present": present,
                "cleanup_outcome": outcome,
            }
            if present:
                seen = (
                    f"the monitor last recorded model_cache_cleanup: {outcome}"
                    if outcome
                    else "no model_cache_cleanup was read before the record was purged"
                )
                verdict["error"] = (
                    f"managed inference endpoint {plan.name} in {self.settings.selected_region} "
                    f"left its model cache on the {MODEL_CACHE_CLAIM} volume after its "
                    f"deletion: {', '.join(present)} still there ({seen})"
                )
            state["removed"] = verdict
            self._persist()
            self.clear_model_cache_probe(record)
        if verdict.get("phase") == "left-behind":
            raise ManagedInferenceValidationError(
                str(verdict.get("error") or "managed inference model cache was left behind")
            )

    def observe_model_cache_cleanup(
        self, record: dict[str, Any], item: dict[str, Any] | None
    ) -> None:
        """Keep the monitor's ``model_cache_cleanup`` when a strong read of the record shows it.

        The absence proof calls it with every read. It only feeds the removal
        check's message; the volume is the verdict.
        """
        if item is None or item.get("lifecycle_id") != record.get("lifecycle_id"):
            return
        outcome = recorded_model_cache_cleanup(item, self.settings.selected_region)
        if outcome is None:
            return
        state = record.setdefault("model_cache", {})
        if isinstance(state, dict):
            state["cleanup_outcome"] = outcome

    def clear_model_cache_probe(self, record: dict[str, Any]) -> None:
        """Delete the probe pod the checkpoint records as not yet deleted, if it is still there.

        ``cleanup_endpoint`` calls it before the absence proof, which counts the
        pod, and every probe calls it before it creates its own.
        """
        state = record.get("model_cache")
        if not isinstance(state, dict):
            return
        error = self._delete_model_cache_probe(record, state)
        if error is not None:
            raise ManagedInferenceValidationError(
                f"managed inference model cache probe pod in {self.settings.selected_region} "
                f"could not be deleted ({error}); inspect the private checkpoint"
            )

    def model_cache_summary(self) -> dict[str, int]:
        """How many legs proved their model cache present while serving, and removed after."""
        counts = {"present": 0, "removed": 0}
        for record in self.records:
            state = _mapping(record.get("model_cache"))
            counts["present"] += _verified(state.get("present"))
            counts["removed"] += _verified(state.get("removed"))
        return counts

    def _model_cache_state(
        self, plan: EndpointPlan, record: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The leg's model cache evidence, or ``None`` for a leg without an S3 model source."""
        if not plan.runtime.uses_model_registry:
            return None
        state = record.setdefault("model_cache", {})
        if not isinstance(state, dict):
            raise ManagedInferenceValidationError(
                "managed inference model cache evidence is invalid"
            )
        return state

    def _list_model_cache(
        self, plan: EndpointPlan, record: dict[str, Any], state: dict[str, Any], *, step: str
    ) -> set[str]:
        """Run one probe pod and return the entries of the volume it listed."""
        self.clear_model_cache_probe(record)
        name = model_cache_probe_pod_name(plan.name)
        namespace = self.settings.namespace
        # Recorded before the create, so the next attempt finds and deletes a
        # pod an interrupted one created.
        state["probe"] = {"pod": name, "namespace": namespace, "step": step, "deleted": False}
        self._persist()
        try:
            self._create_model_cache_probe(record, name)
            self._wait_for_model_cache_probe(record, name)
            return self._model_cache_listing(record, name)
        except Exception:
            # Best effort; what is left is deleted before the next attempt.
            self._delete_model_cache_probe(record, state)
            raise

    def _probe_error(self, name: str, what: str) -> ManagedInferenceValidationError:
        return ManagedInferenceValidationError(
            f"managed inference model cache probe pod {self.settings.namespace}/{name} in "
            f"{self.settings.selected_region} {what}"
        )

    def _probe_kubectl(
        self, record: dict[str, Any], stage: str, *arguments: str, **kwargs: Any
    ) -> tuple[int, str, str]:
        """One kubectl call of the probe; a call that cannot run is recorded and raised."""
        try:
            code, stdout, stderr = self.kubectl(
                *arguments, timeout=float(self.settings.command_timeout_seconds), **kwargs
            )
        except Exception as exc:
            self._record_failure(record, stage, exc)
            raise ManagedInferenceValidationError(
                f"managed inference model cache probe in {self.settings.selected_region} could "
                "not run kubectl; inspect the private checkpoint"
            ) from None
        if code != 0:
            record["last_kubectl_error"] = {
                "argv": list(arguments),
                "returncode": code,
                "stdout": stdout[-_OUTPUT_LIMIT:],
                "stderr": stderr[-_OUTPUT_LIMIT:],
            }
            self._persist()
        return code, stdout, stderr

    def _create_model_cache_probe(self, record: dict[str, Any], name: str) -> None:
        code, _stdout, _stderr = self._probe_kubectl(
            record,
            "model-cache-probe",
            "create",
            "--namespace",
            self.settings.namespace,
            "--filename",
            "-",
            input=json.dumps(self._model_cache_probe_pod(name)),
        )
        if code != 0:
            raise self._probe_error(
                name, f"could not be created (kubectl exit {code}); inspect the private checkpoint"
            )

    def _wait_for_model_cache_probe(self, record: dict[str, Any], name: str) -> None:
        """Return once the probe pod has succeeded; raise with what was seen otherwise."""
        deadline = time.monotonic() + MODEL_CACHE_PROBE_TIMEOUT_SECONDS
        seen = "not read yet"
        while True:
            if time.monotonic() >= deadline:
                raise self._probe_error(
                    name, f"did not finish within {MODEL_CACHE_PROBE_TIMEOUT_SECONDS}s ({seen})"
                )
            pod = self._kubectl_json(
                record,
                "get",
                "pod",
                name,
                "--namespace",
                self.settings.namespace,
                "--output",
                "json",
                deadline=deadline,
            )
            if not isinstance(pod, dict):
                raise self._probe_error(name, "disappeared before it listed the volume")
            status = _mapping(pod.get("status"))
            seen = _pod_summary(status)
            if status.get("phase") == "Succeeded":
                return
            if status.get("phase") == "Failed":
                code, stdout, stderr = self._probe_kubectl(
                    record, "model-cache-probe", *self._logs_argv(name)
                )
                output = (stdout if code == 0 else stderr).strip()[-_SUMMARY_LIMIT:]
                raise self._probe_error(name, f"failed ({seen}): {output or 'no output'}")
            time.sleep(
                min(
                    float(self.settings.poll_interval_seconds),
                    max(0.0, deadline - time.monotonic()),
                )
            )

    def _model_cache_listing(self, record: dict[str, Any], name: str) -> set[str]:
        code, stdout, _stderr = self._probe_kubectl(
            record, "model-cache-probe", *self._logs_argv(name)
        )
        if code != 0:
            raise self._probe_error(
                name, f"listed the volume, but its output could not be read (kubectl exit {code})"
            )
        return {line.strip() for line in stdout.splitlines() if line.strip()}

    def _logs_argv(self, name: str) -> tuple[str, ...]:
        return (
            "logs",
            name,
            "--namespace",
            self.settings.namespace,
            "--container",
            _PROBE_CONTAINER,
        )

    def _delete_model_cache_probe(
        self, record: dict[str, Any], state: dict[str, Any]
    ) -> str | None:
        """Delete the recorded probe pod and wait until it is gone; what went wrong, if anything.

        A pod at the probe's name that does not carry this run's probe labels
        is left alone: a matching name is never proof of ownership.
        """
        probe = state.get("probe")
        if not isinstance(probe, dict) or probe.get("deleted") is True:
            return None
        name, namespace = probe.get("pod"), probe.get("namespace")
        if not isinstance(name, str) or not isinstance(namespace, str):
            return "the checkpoint's probe pod record is invalid"
        try:
            pod = self._kubectl_json(
                record, "get", "pod", name, "--namespace", namespace, "--output", "json"
            )
        except ManagedInferenceValidationError:
            return f"{namespace}/{name} could not be read"
        if isinstance(pod, dict):
            labels = _mapping(_mapping(pod.get("metadata")).get("labels"))
            if labels.get(_RUN_JOB_LABEL) != _run_token(self.settings.run_id) or (
                labels.get(_PATH_JOB_LABEL) != MODEL_CACHE_PROBE_PATH
            ):
                return f"{namespace}/{name} does not carry this run's probe labels"
            try:
                code, _stdout, _stderr = self._probe_kubectl(
                    record,
                    "model-cache-probe",
                    "delete",
                    "pod",
                    name,
                    "--namespace",
                    namespace,
                    "--ignore-not-found",
                    "--wait=true",
                    "--timeout=120s",
                )
            except ManagedInferenceValidationError:
                return f"kubectl delete of {namespace}/{name} could not run"
            if code != 0:
                return f"kubectl delete of {namespace}/{name} exited {code}"
        probe["deleted"] = True
        self._persist()
        return None

    def _model_cache_probe_pod(self, name: str) -> dict[str, Any]:
        """The pod that lists the inference namespace's model cache volume, read-only."""
        labels = {
            "app.kubernetes.io/name": "gco-live-release-validation",
            _RUN_JOB_LABEL: _run_token(self.settings.run_id),
            _PATH_JOB_LABEL: MODEL_CACHE_PROBE_PATH,
        }
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": name,
                "namespace": self.settings.namespace,
                "labels": labels,
                # A node consolidated away under the listing would void it.
                "annotations": {"karpenter.sh/do-not-disrupt": "true"},
            },
            "spec": {
                "restartPolicy": "Never",
                "activeDeadlineSeconds": MODEL_CACHE_PROBE_TIMEOUT_SECONDS,
                "automountServiceAccountToken": False,
                "enableServiceLinks": False,
                "securityContext": {
                    "runAsNonRoot": True,
                    "runAsUser": MODEL_CACHE_OWNER_ID,
                    "runAsGroup": MODEL_CACHE_OWNER_ID,
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "containers": [
                    {
                        "name": _PROBE_CONTAINER,
                        "image": AWS_CLI_IMAGE,
                        "command": ["ls"],
                        "args": ["-1A", "--", MODEL_CACHE_MOUNT_DIR],
                        "resources": {
                            "requests": {"cpu": "50m", "memory": "64Mi"},
                            "limits": {"cpu": "500m", "memory": "128Mi"},
                        },
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]},
                        },
                        "volumeMounts": [
                            {
                                "name": _PROBE_VOLUME,
                                "mountPath": MODEL_CACHE_MOUNT_DIR,
                                "readOnly": True,
                            }
                        ],
                    }
                ],
                "volumes": [
                    {
                        "name": _PROBE_VOLUME,
                        "persistentVolumeClaim": {"claimName": MODEL_CACHE_CLAIM, "readOnly": True},
                    }
                ],
            },
        }
