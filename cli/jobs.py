"""
Job management for GCO CLI.

Provides functionality to submit, query, and manage jobs across GCO clusters.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests
import yaml

from gco.job_admission import TRAINJOB_API_VERSION, apply_keep_warm, apply_sandbox
from gco.job_envelope import build_job_message
from gco.local_zones import apply_local_zone_placement

from .aws_client import APIRequestError, api_path_segment, get_aws_client
from .config import GCOConfig, get_config

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``JobManager.submit_job`` -> ``diagrams/code_diagrams/cli/jobs.JobManager_submit_job.html``
#     (PNG: ``diagrams/code_diagrams/cli/jobs.JobManager_submit_job.png``)
#   * ``JobManager.submit_job_sqs`` -> ``diagrams/code_diagrams/cli/jobs.JobManager_submit_job_sqs.html``
#     (PNG: ``diagrams/code_diagrams/cli/jobs.JobManager_submit_job_sqs.png``)
#   * ``JobManager.get_job_logs`` -> ``diagrams/code_diagrams/cli/jobs.JobManager_get_job_logs.html``
#     (PNG: ``diagrams/code_diagrams/cli/jobs.JobManager_get_job_logs.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


logger = __import__("logging").getLogger(__name__)

#: ``GET /api/v1/jobs`` serves at most this many jobs per page.
JOBS_PAGE_MAX = 1000


def _format_duration(seconds: int) -> str:
    """Format seconds into a human-readable duration string."""
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h{mins:02d}m{secs:02d}s"


# CloudWatch Logs fallback naming. The CloudWatch Observability add-on's Fluent
# Bit tails /var/log/containers/*.log with tag ``application.*`` and writes each
# file to a stream named ``<node-host>-application.var.log.containers.<file>``,
# where the kubelet names the file ``<pod>_<namespace>_<container>-<id>.log``.
_CONTAINER_LOG_STREAM_PREFIX = r"application\.var\.log\.containers\."
#: Job names are DNS-1123 subdomains (dots allowed) of at most 63 characters.
_K8S_SUBDOMAIN = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
#: Namespaces and container names are DNS-1123 labels.
_K8S_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
#: The API server cuts a ``generateName`` prefix to 58 characters before it
#: appends the 5-character random suffix (63 - 5).
_GENERATED_NAME_PREFIX_MAX = 58
_RANDOM_POD_SUFFIX = "[a-z0-9]{5}"


def _require_k8s_name(value: str, what: str, pattern: re.Pattern[str]) -> str:
    """Return *value* if it is a valid Kubernetes name of the given kind.

    The CloudWatch Logs Insights query embeds these names in a regular
    expression, so validation is what keeps a quote or a slash in user input
    from changing the query.
    """
    if len(value) > 63 or pattern.fullmatch(value) is None:
        raise ValueError(f"{what} {value!r} is not a valid Kubernetes name")
    return value


def _job_pod_name_regex(job_name: str, index: int | None = None) -> str:
    """Regex for the names of the pods a batch Job named *job_name* creates.

    The Job controller names pods ``<job>-<random5>`` (NonIndexed) or
    ``<job>-<index>-<random5>`` (Indexed), and the API server truncates the
    part before the random suffix to 58 characters. With *index* only that
    completion index matches. *job_name* must already be validated: dots are
    the only regex metacharacter a Kubernetes name can contain.
    """

    def literal(text: str) -> str:
        return text.replace(".", r"\.")

    if index is not None:
        return literal(f"{job_name}-{index}-"[:_GENERATED_NAME_PREFIX_MAX]) + _RANDOM_POD_SUFFIX
    base = f"{job_name}-"
    room = _GENERATED_NAME_PREFIX_MAX - len(base)
    if room <= 0:
        return literal(base[:_GENERATED_NAME_PREFIX_MAX]) + _RANDOM_POD_SUFFIX
    # An Indexed pod's "<index>-" is cut like the rest of the prefix: it fits
    # whole, or only its first ``room`` characters (digits) survive.
    index_part = "[0-9]" if room == 1 else f"(?:[0-9]{{1,{room - 1}}}-|[0-9]{{{room}}})"
    return f"{literal(base)}(?:{index_part})?{_RANDOM_POD_SUFFIX}"


def job_log_stream_regex(
    job_name: str, namespace: str, container: str | None = None, node: int = 0
) -> str:
    """Regex for the Container Insights log streams of one job's pods.

    Matches the batch Job's own pods and, for a Kubeflow TrainJob of that
    name, the rank-*node* pod of its child Job ``<name>-node-0`` (the same
    pod ``gco jobs logs --node`` reads from the API). The namespace and,
    when given, the container must match exactly, so a job named ``train``
    never picks up ``pretrain-...`` or ``train-v2-...`` streams.
    """
    _require_k8s_name(job_name, "job name", _K8S_SUBDOMAIN)
    _require_k8s_name(namespace, "namespace", _K8S_LABEL)
    if container is not None:
        _require_k8s_name(container, "container name", _K8S_LABEL)
    container_part = container if container is not None else _K8S_LABEL.pattern
    pods = (
        f"(?:{_job_pod_name_regex(job_name)}"
        f"|{_job_pod_name_regex(f'{job_name}-node-0', index=node)})"
    )
    return (
        f"{_CONTAINER_LOG_STREAM_PREFIX}{pods}_{namespace}_{container_part}"
        r"-[0-9a-f]+\.log$"
    )


def resolve_submission_identity(
    result: Any,
    *,
    fallback_name: str | None = None,
    fallback_namespace: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve the submitted Job name and namespace from supported responses.

    API submissions return resource-status dictionaries, while direct kubectl
    submissions return a top-level ``job_name`` and a ``resources`` list of
    human-readable strings. Only mapping-shaped resources are inspected, so
    direct response lines can never be mistaken for response envelopes.
    """
    if not isinstance(result, Mapping):
        return fallback_name, fallback_namespace

    raw_resources = result.get("resources") or []
    if isinstance(raw_resources, Mapping):
        raw_resources = [raw_resources]
    resources = [resource for resource in raw_resources if isinstance(resource, Mapping)]
    job_resources = [
        resource for resource in resources if str(resource.get("kind", "")).lower() == "job"
    ]

    explicit_job_name = result.get("job_name")
    resource_with_name = next(
        (resource for resource in job_resources if resource.get("name")), None
    )
    job_name = (
        str(explicit_job_name)
        if explicit_job_name
        else str(resource_with_name.get("name"))
        if resource_with_name is not None
        else fallback_name
    )

    matching_resource = next(
        (resource for resource in job_resources if resource.get("name") == job_name),
        resource_with_name,
    )
    resource_namespace = matching_resource.get("namespace") if matching_resource else None
    envelope_namespace = result.get("namespace")
    namespace = (
        str(resource_namespace)
        if resource_namespace
        else str(envelope_namespace)
        if envelope_namespace
        else fallback_namespace
    )
    return job_name, namespace


def _extract_image_refs(spec: dict[str, Any]) -> list[str]:
    """Extract container image refs from a parsed Job spec.

    The API surface for a Job carries ``spec.template.spec.containers`` and
    ``spec.template.spec.initContainers`` lists, each entry of which has
    a ``name`` and an ``image`` URI. Returns an alphabetically-sorted,
    deduplicated list so the output is stable across calls — orphan-image
    cross-references rely on set equality.
    """
    refs: set[str] = set()
    template = spec.get("template") if isinstance(spec, dict) else None
    pod_spec = template.get("spec") if isinstance(template, dict) else None
    if not isinstance(pod_spec, dict):
        return []
    for key in ("containers", "initContainers"):
        items = pod_spec.get(key, [])
        if not isinstance(items, list):
            continue
        for entry in items:
            if not isinstance(entry, dict):
                continue
            image = entry.get("image")
            if isinstance(image, str) and image:
                refs.add(image)
    return sorted(refs)


def _extract_scheduling(payload: dict[str, Any]) -> dict[str, Any]:
    """Pull the node-placement block out of a job or pods API response.

    Absent on responses that predate the field (an older regional bridge) and
    on the list endpoint, which deliberately does not pay for a Node read per
    job. Both cases yield empty placement rather than an error: an absent
    instance type is honest, a guessed one is not.
    """
    scheduling = payload.get("scheduling")
    if not isinstance(scheduling, dict):
        return {}

    def _text(key: str) -> str | None:
        value = scheduling.get(key)
        return value if isinstance(value, str) else None

    def _count(key: str) -> int | None:
        # A bridge that predates the field reports nothing, which must read as
        # "unknown" (None) rather than as a confident zero.
        value = scheduling.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    nodes = scheduling.get("nodes")
    labels = scheduling.get("node_labels")
    phases = scheduling.get("pod_phases")
    unscheduled = scheduling.get("unscheduled")
    return {
        "node_name": _text("node_name"),
        "node_instance_type": _text("node_instance_type"),
        "node_capacity_type": _text("node_capacity_type"),
        "node_labels": dict(labels) if isinstance(labels, dict) else {},
        "nodes": list(nodes) if isinstance(nodes, list) else [],
        "pod_phase": _text("pod_phase"),
        "pod_phases": dict(phases) if isinstance(phases, dict) else {},
        "scheduled_pods": _count("scheduled_pods"),
        "unscheduled_pods": _count("unscheduled_pods"),
        "unscheduled": [dict(pod) for pod in unscheduled if isinstance(pod, dict)]
        if isinstance(unscheduled, list)
        else [],
        "node_lookup_error": _text("node_lookup_error"),
    }


def job_status(job_data: Mapping[str, Any]) -> str:
    """A Job's verdict from its API record: pending, running, succeeded or failed.

    The API's own ``computed_status`` wins when present. Otherwise the verdict
    is derived the way the API derives it, from the terminal conditions and
    the active pod count, so a record from a bridge that does not report the
    field (the list route did not, before it was added) still reads correctly
    instead of as "unknown".
    """
    computed = job_data.get("computed_status")
    if isinstance(computed, str) and computed:
        return computed
    status_data = job_data.get("status")
    if not isinstance(status_data, Mapping):
        return "pending"
    for condition in status_data.get("conditions") or []:
        if not isinstance(condition, Mapping) or condition.get("status") != "True":
            continue
        if condition.get("type") == "Complete":
            return "succeeded"
        if condition.get("type") == "Failed":
            return "failed"
    active = status_data.get("active")
    return "running" if isinstance(active, int) and active > 0 else "pending"


#: The condition types that end a Job, and a TrainJob: the Job controller adds
#: one, with status ``"True"``, once the Job has succeeded or failed and its
#: pods have terminated.
TERMINAL_CONDITION_TYPES = ("Complete", "Failed")


def _optional_text(value: object) -> str | None:
    """``value`` when it is a string, else None."""
    return value if isinstance(value, str) else None


def terminal_condition(status_data: Mapping[str, Any]) -> dict[str, str | None] | None:
    """The condition that ended a Job, as ``type``, ``reason``, ``message``, ``lastTransitionTime``.

    Kubernetes ends a Job with a ``Complete`` or ``Failed`` condition whose
    status is ``"True"``. A failed Job's ``reason`` says why the Job controller
    failed it: ``BackoffLimitExceeded`` (more pods failed than
    ``spec.backoffLimit`` allows), ``PodFailurePolicy`` (a ``FailJob`` rule of
    the pod failure policy matched; the message names the pod, the container
    and the exit code), ``DeadlineExceeded`` (``activeDeadlineSeconds``
    passed), and so on. The controller records the same reason as an event
    on the Job, but events last about an hour; the condition stays with the
    Job.

    None until the Job has ended: while it runs, and while the
    ``FailureTarget`` or ``SuccessCriteriaMet`` condition the controller sets
    first waits for the last pods to terminate. :func:`job_status` reads the
    Job as unfinished then too.
    """
    conditions = status_data.get("conditions")
    if not isinstance(conditions, list):
        return None
    for condition in conditions:
        if (
            isinstance(condition, Mapping)
            and condition.get("type") in TERMINAL_CONDITION_TYPES
            and condition.get("status") == "True"
        ):
            return {
                "type": str(condition["type"]),
                "reason": _optional_text(condition.get("reason")),
                "message": _optional_text(condition.get("message")),
                "lastTransitionTime": _optional_text(condition.get("lastTransitionTime")),
            }
    return None


def _backoff_limit(spec: Mapping[str, Any]) -> int | None:
    """``spec.backoffLimit``, or None when the response carries no integer there."""
    value = spec.get("backoffLimit")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_timestamp(value: object) -> datetime | None:
    """An API timestamp (``Z`` or offset form) as an aware datetime, else None."""
    if not isinstance(value, str) or not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _finished_at(status_data: Mapping[str, Any]) -> datetime | None:
    """When a Job finished: ``completionTime``, else its ``Failed`` condition's transition.

    Kubernetes sets ``completionTime`` only for a Job that succeeds, so a
    failed Job's end is the moment its ``Failed`` condition turned true (the
    TrainJob parser reads TrainJobs the same way). Without this a failed
    Job's ``duration_seconds`` would count up to the present forever.
    """
    completed = _parse_timestamp(status_data.get("completionTime"))
    if completed is not None:
        return completed
    for condition in status_data.get("conditions") or []:
        if (
            isinstance(condition, Mapping)
            and condition.get("type") == "Failed"
            and condition.get("status") == "True"
        ):
            return _parse_timestamp(condition.get("lastTransitionTime"))
    return None


def parse_job_info(job_data: Mapping[str, Any], region: str) -> JobInfo:
    """A Job record from any jobs API route (one Region or the aggregator) as JobInfo."""
    metadata = job_data.get("metadata") or {}
    status_data = job_data.get("status") or {}
    spec = job_data.get("spec") or {}
    keep_warm = job_data.get("keep_warm")
    pod_terminations = job_data.get("pod_terminations")
    return JobInfo(
        name=metadata.get("name", ""),
        namespace=metadata.get("namespace", "default"),
        region=region,
        status=job_status(job_data),
        created_time=_parse_timestamp(metadata.get("creationTimestamp")),
        start_time=_parse_timestamp(status_data.get("startTime")),
        completion_time=_finished_at(status_data),
        active_pods=status_data.get("active", 0) or 0,
        succeeded_pods=status_data.get("succeeded", 0) or 0,
        failed_pods=status_data.get("failed", 0) or 0,
        backoff_limit=_backoff_limit(spec),
        terminal_condition=terminal_condition(status_data),
        parallelism=spec.get("parallelism", 1),
        completions=spec.get("completions", 1),
        labels=metadata.get("labels", {}) or {},
        image_refs=_extract_image_refs(dict(spec)),
        keep_warm=keep_warm if isinstance(keep_warm, dict) else None,
        pod_terminations=pod_terminations if isinstance(pod_terminations, dict) else None,
        uid=metadata.get("uid") if isinstance(metadata.get("uid"), str) else None,
        **_extract_scheduling(dict(job_data)),
    )


@dataclass
class JobInfo:
    """Information about a Kubernetes job."""

    name: str
    namespace: str
    region: str
    status: str  # "pending", "running", "succeeded", "failed"
    created_time: datetime | None = None
    start_time: datetime | None = None
    completion_time: datetime | None = None
    active_pods: int = 0
    succeeded_pods: int = 0
    failed_pods: int = 0
    # ``spec.backoffLimit``: how many pod failures the Job allows before the
    # Job controller fails it with ``BackoffLimitExceeded``. None when the
    # response carries none (a TrainJob, an aggregator entry without a spec).
    backoff_limit: int | None = None
    # Why Kubernetes ended the Job, which ``status`` alone does not say: the
    # ``Complete`` or ``Failed`` condition as ``{"type", "reason", "message",
    # "lastTransitionTime"}`` (:func:`terminal_condition`), for example
    # ``BackoffLimitExceeded``, ``PodFailurePolicy`` (the message names the
    # container and its exit code) or ``DeadlineExceeded``. It stays on the
    # Job after its events expire. None while the Job has not ended.
    terminal_condition: dict[str, Any] | None = None
    parallelism: int = 1
    completions: int = 1
    labels: dict[str, str] = field(default_factory=dict)
    image_refs: list[str] = field(default_factory=list)

    # Where the job's pods actually landed. A job constrained to a *set* of
    # interchangeable instance types is placed by Karpenter within that set,
    # so the manifest records only what the run was authorized to use. These
    # record what it used, which is what cost reconciliation and
    # "did this fail on the smaller box?" both need.
    #
    # ``node_*`` describe the earliest-created scheduled pod; ``nodes`` lists
    # every node involved (a retried job can move between instance types) with
    # the pods on each. All are unset when nothing is scheduled yet, when the
    # pods have been garbage-collected, or on the list endpoint, which does not
    # pay for a Node read per job.
    node_name: str | None = None
    node_instance_type: str | None = None
    node_capacity_type: str | None = None
    node_labels: dict[str, str] = field(default_factory=dict)
    nodes: list[dict[str, Any]] = field(default_factory=list)

    # What the pods themselves are doing. ``status`` above is the *Job's*
    # verdict, and a Job whose only pod cannot be scheduled still reports
    # ``running``; these fields are how a caller tells "the container is
    # training" from "a Job object exists and nothing is placed".
    #
    # ``pod_phase`` is the phase every pod shares (None the moment they
    # disagree — it never summarizes a Pending pod away), ``pod_phases`` counts
    # pods by phase, ``scheduled_pods`` / ``unscheduled_pods`` split them by
    # whether a node was assigned, and ``unscheduled`` names each unplaced pod
    # with the ``PodScheduled`` condition's ``reason`` / ``message`` / ``since``.
    # The counts are None, not 0, when the regional bridge predates them:
    # absent stays absent.
    pod_phase: str | None = None
    pod_phases: dict[str, int] = field(default_factory=dict)
    scheduled_pods: int | None = None
    unscheduled_pods: int | None = None
    unscheduled: list[dict[str, Any]] = field(default_factory=list)
    # Why node hardware is missing when it is (RBAC refusal, node reclaimed,
    # pod listing failed). Evidence for the caller, never folded into ``status``.
    node_lookup_error: str | None = None
    # Idle intervals of keep-warm GPU nodes this Job's pods left behind
    # (``{"idle": [...], "idle_seconds": int, "open": bool}``, gco.keep_warm),
    # or None when there are none or the regional bridge predates them.
    keep_warm: dict[str, Any] | None = None
    # How each pod that did not simply succeed ended, as the health monitor
    # recorded it on the Job (``{"pods": [...], "omitted": int}``,
    # gco.pod_terminations), so it outlasts the pods, their nodes and their
    # events; None when nothing was recorded or the regional bridge predates it.
    pod_terminations: dict[str, Any] | None = None
    # The Kubernetes UID of this incarnation of the Job. ``delete_job`` takes
    # it as ``expected_uid`` so a delete aimed at a finished Job can never
    # remove a newer Job that has since reused its name.
    uid: str | None = None

    @property
    def is_complete(self) -> bool:
        return self.status in ("succeeded", "failed")

    @property
    def duration_seconds(self) -> int | None:
        if self.start_time and self.completion_time:
            return int((self.completion_time - self.start_time).total_seconds())
        if self.start_time:
            return int((datetime.now(UTC) - self.start_time).total_seconds())
        return None


class JobsReadError(RuntimeError):
    """The jobs of one or more Regions could not be read.

    ``errors`` holds one ``{"region", "error"}`` entry per Region that was not
    read, in the order queried; ``jobs`` holds the jobs of every Region that was.
    """

    def __init__(self, jobs: list[JobInfo], errors: list[dict[str, str]]) -> None:
        super().__init__("; ".join(f"{entry['region']}: {entry['error']}" for entry in errors))
        self.jobs = jobs
        self.errors = errors


class JobManager:
    """
    Manages jobs across GCO clusters.

    Provides:
    - Job submission with region targeting
    - Job status queries across regions
    - Job logs retrieval
    - Job deletion
    """

    def __init__(self, config: GCOConfig | None = None):
        self.config = config or get_config()
        self._aws_client = get_aws_client(self.config)

    def load_manifests(self, path: str) -> list[dict[str, Any]]:
        """
        Load Kubernetes manifests from a file or directory.

        Args:
            path: Path to YAML file or directory containing YAML files

        Returns:
            List of manifest dictionaries
        """
        manifests = []
        path_obj = Path(path)

        if path_obj.is_file():
            manifests.extend(self._load_yaml_file(path_obj))
        elif path_obj.is_dir():
            for yaml_file in sorted(path_obj.glob("*.yaml")):
                manifests.extend(self._load_yaml_file(yaml_file))
            for yaml_file in sorted(path_obj.glob("*.yml")):
                manifests.extend(self._load_yaml_file(yaml_file))
        else:
            raise FileNotFoundError(f"Path not found: {path}")

        return manifests

    def _load_yaml_file(self, path: Path) -> list[dict[str, Any]]:
        """Load manifests from a single YAML file."""
        # Imported here, not at the top: the manifest processor imports the
        # Kubernetes client, which every other gco command would then load
        # at start-up without using it.
        from gco.services.manifest_processor import safe_load_all_yaml

        with open(path, encoding="utf-8") as f:
            return safe_load_all_yaml(f, allow_aliases=False)

    def submit_job(
        self,
        manifests: str | list[dict[str, Any]],
        namespace: str | None = None,
        target_region: str | None = None,
        dry_run: bool = False,
        labels: dict[str, str] | None = None,
        sandbox: str | None = None,
        keep_warm: bool = False,
        local_zone: str | None = None,
        allow_local_zones: bool = False,
    ) -> dict[str, Any]:
        """
        Submit a job to GCO.

        Args:
            manifests: Path to manifest file/directory or list of manifest dicts
            namespace: Fallback namespace for manifests that don't declare
                their own. When set, each manifest's ``metadata.namespace`` is
                filled in only if missing — existing values are preserved so
                users who've declared a target namespace in the manifest can
                rely on it reaching the server untouched. Server-side
                validation enforces the allowlist.
            target_region: Force job to specific region
            dry_run: Validate without applying
            labels: Additional labels to add to manifests
            sandbox: Run every pod in an AWS Nitro Sandbox of this mode
                (``gco.job_admission.SANDBOX_MODES``)
            keep_warm: Run on the keep-warm GPU pool
                (``gco.job_admission.apply_keep_warm``)
            local_zone: Pin every pod to this Local Zone, or
            allow_local_zones: let pods overflow into the Region's Local Zones
                (``gco.local_zones.apply_local_zone_placement``)

        Returns:
            Submission result dictionary
        """
        # Load manifests if path provided
        manifest_list = self.load_manifests(manifests) if isinstance(manifests, str) else manifests

        # Apply the explicit or configured namespace as a fallback only —
        # preserve any namespace declared by an individual manifest.
        effective_namespace = namespace or self.config.default_namespace
        for manifest in manifest_list:
            if "metadata" not in manifest:
                manifest["metadata"] = {}
            manifest["metadata"].setdefault("namespace", effective_namespace)

        # Apply additional labels
        if labels:
            for manifest in manifest_list:
                if "labels" not in manifest["metadata"]:
                    manifest["metadata"]["labels"] = {}
                manifest["metadata"]["labels"].update(labels)

        if sandbox:
            apply_sandbox(manifest_list, sandbox)
        if keep_warm:
            apply_keep_warm(manifest_list)
        apply_local_zone_placement(
            manifest_list, local_zone=local_zone, allow_local_zones=allow_local_zones
        )

        # Submit via API
        return self._aws_client.submit_manifests(
            manifests=manifest_list,
            namespace=effective_namespace,
            target_region=target_region,
            dry_run=dry_run,
        )

    def submit_job_direct(
        self,
        manifests: str | list[dict[str, Any]],
        region: str,
        namespace: str | None = None,
        dry_run: bool = False,
        labels: dict[str, str] | None = None,
        sandbox: str | None = None,
        keep_warm: bool = False,
        local_zone: str | None = None,
        allow_local_zones: bool = False,
        server: str | None = None,
        tls_server_name: str | None = None,
    ) -> dict[str, Any]:
        """
        Submit a job directly to a regional cluster using kubectl.

        This bypasses the API Gateway and submits directly to the EKS cluster
        using kubectl. Requires:
        - kubectl installed and in PATH
        - EKS access entry configured for your IAM principal
        - AWS credentials with eks:DescribeCluster permission

        Args:
            manifests: Path to manifest file/directory or list of manifest dicts
            region: Target region for direct submission (required)
            namespace: Fallback namespace for manifests that don't declare
                their own. When set, each manifest's ``metadata.namespace`` is
                filled in only if missing — existing values are preserved so
                users who've declared a target namespace in the manifest can
                rely on it reaching ``kubectl apply`` untouched.
            dry_run: Validate without applying
            labels: Additional labels to add to manifests
            sandbox: Run every pod in an AWS Nitro Sandbox of this mode
                (``gco.job_admission.SANDBOX_MODES``)
            keep_warm: Run on the keep-warm GPU pool
                (``gco.job_admission.apply_keep_warm``)
            local_zone: Pin every pod to this Local Zone, or
            allow_local_zones: let pods overflow into the Region's Local Zones
                (``gco.local_zones.apply_local_zone_placement``)
            server: kubectl ``--server`` for an SSM tunnel to the private API
                endpoint (``cli.cluster_tunnel.via_ssm_route``); ``None`` keeps
                the kubeconfig endpoint
            tls_server_name: The endpoint host name TLS verifies against
                through that tunnel

        Returns:
            Submission result dictionary
        """
        import subprocess
        import tempfile
        import uuid

        # Load manifests if path provided
        manifest_list = self.load_manifests(manifests) if isinstance(manifests, str) else manifests

        # Apply the explicit or configured namespace as a fallback only —
        # preserve any namespace declared by an individual manifest.
        effective_namespace = namespace or self.config.default_namespace
        for manifest in manifest_list:
            if "metadata" not in manifest:
                manifest["metadata"] = {}
            manifest["metadata"].setdefault("namespace", effective_namespace)

        # Apply additional labels
        if labels:
            for manifest in manifest_list:
                if "labels" not in manifest["metadata"]:
                    manifest["metadata"]["labels"] = {}
                manifest["metadata"]["labels"].update(labels)

        if sandbox:
            apply_sandbox(manifest_list, sandbox)
        if keep_warm:
            apply_keep_warm(manifest_list)
        apply_local_zone_placement(
            manifest_list, local_zone=local_zone, allow_local_zones=allow_local_zones
        )

        # Get cluster name from stack
        stack = self._aws_client.get_regional_stack(region)
        if not stack:
            raise ValueError(f"No GCO stack found in region {region}")

        cluster_name = stack.cluster_name

        # Update kubeconfig for the cluster. Every kubectl call below names the
        # cluster's context: with a tunnel-pinned entry the current context can
        # belong to another cluster.
        from .cluster_ui import kubectl_server_flags
        from .kubectl_helpers import kubectl_context_flags, update_kubeconfig

        context_flags = [
            *kubectl_context_flags(update_kubeconfig(cluster_name, region)),
            *kubectl_server_flags(server, tls_server_name),
        ]

        # Handle existing Job resources before applying
        warnings: list[str] = []
        if not dry_run:
            for manifest in manifest_list:
                if manifest.get("kind") != "Job":
                    continue
                job_name = manifest.get("metadata", {}).get("name")
                job_ns = manifest.get("metadata", {}).get("namespace", effective_namespace)
                if not job_name:
                    continue

                existing_status = self._get_kubectl_job_status(
                    job_name, job_ns, context_flags=context_flags
                )
                if existing_status is None:
                    # No existing job — nothing to do
                    continue

                if existing_status in ("complete", "failed"):
                    # Finished job — safe to delete and replace
                    subprocess.run(
                        ["kubectl", *context_flags, "delete", "job", job_name, "-n", job_ns],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                else:
                    # Job is still active — auto-rename to avoid collision
                    suffix = uuid.uuid4().hex[:5]
                    new_name = f"{job_name}-{suffix}"
                    original_name = job_name
                    manifest["metadata"]["name"] = new_name
                    warnings.append(
                        f"Job '{original_name}' is still running in namespace "
                        f"'{job_ns}'. Renamed new submission to '{new_name}'."
                    )
                    logger.warning(
                        "Job %s is active in %s, renamed to %s",
                        original_name,
                        job_ns,
                        new_name,
                    )

        # Write manifests to temp file
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump_all(manifest_list, f)
            f.flush()  # Ensure content is written before using f.name
            temp_path = f.name  # nosemgrep: tempfile-without-flush

        try:
            # Build kubectl command
            kubectl_cmd = ["kubectl", *context_flags, "apply", "-f", temp_path]

            if dry_run:
                kubectl_cmd.extend(["--dry-run=client"])

            # Run kubectl apply
            result = subprocess.run(
                kubectl_cmd,
                capture_output=True,
                text=True,
                check=False,
            )  # nosemgrep: dangerous-subprocess-use-audit - kubectl_cmd is a list ["kubectl","apply","-f",temp_path]; temp_path is a secure tempfile, not user input

            if result.returncode != 0:
                raise RuntimeError(f"kubectl apply failed: {result.stderr}")

            # Parse output to get job name
            output_lines = result.stdout.strip().split("\n")
            created_resources = []
            for line in output_lines:
                if line:
                    created_resources.append(line)

            # Get the actual Job identity from the submitted manifest. The
            # name may have been changed above to avoid an active-job collision,
            # and a manifest-declared namespace takes precedence over the CLI
            # fallback.
            job_name = None
            job_namespace = effective_namespace
            for manifest in manifest_list:
                if manifest.get("kind") == "Job":
                    metadata = manifest.get("metadata", {})
                    job_name = metadata.get("name")
                    job_namespace = metadata.get("namespace") or job_namespace
                    break

            response: dict[str, Any] = {
                "status": "success",
                "method": "kubectl",
                "cluster": cluster_name,
                "region": region,
                "namespace": job_namespace,
                "job_name": job_name,
                "dry_run": dry_run,
                "resources": created_resources,
                "output": result.stdout,
            }
            if warnings:
                response["warnings"] = warnings
            return response

        finally:
            # Clean up temp file
            import os

            os.unlink(temp_path)

    def _get_kubectl_job_status(
        self, job_name: str, namespace: str, *, context_flags: Sequence[str] = ()
    ) -> str | None:
        """Check the status of an existing Job via kubectl.

        ``context_flags`` selects the cluster's kubeconfig context
        (:func:`cli.kubectl_helpers.kubectl_context_flags`).

        Returns:
            "complete", "failed", "active", or None if the job doesn't exist.
        """
        import json
        import subprocess

        result = subprocess.run(
            [
                "kubectl",
                *context_flags,
                "get",
                "job",
                job_name,
                "-n",
                namespace,
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return None  # Job doesn't exist

        try:
            job_data = json.loads(result.stdout)
        except json.JSONDecodeError, KeyError:
            return None

        conditions = job_data.get("status", {}).get("conditions") or []
        for condition in conditions:
            cond_type = condition.get("type", "")
            cond_status = condition.get("status", "")
            if cond_type == "Complete" and cond_status == "True":
                return "complete"
            if cond_type == "Failed" and cond_status == "True":
                return "failed"
        return "active"

    def list_jobs(
        self,
        region: str | None = None,
        namespace: str | None = None,
        status: str | None = None,
        all_regions: bool = False,
        limit: int | None = None,
    ) -> list[JobInfo]:
        """
        List jobs across GCO clusters.

        Args:
            region: Specific region to query
            namespace: Filter by namespace
            status: Filter by status
            all_regions: Query all discovered regions
            limit: Maximum jobs to return per region, read across as many
                API pages as that takes; None reads every page

        Returns:
            List of JobInfo objects (newest first within a region, the
            API's default order)

        Raises:
            JobsReadError: With ``all_regions``, once every region has been
                queried, when any could not be read; it carries the jobs of
                the regions that were read and names each one that was not.
            Exception: Whatever the single-region read raised (HTTP error,
                missing regional API, credentials).
        """
        jobs = []

        if all_regions:
            # Query all discovered regional stacks
            stacks = self._aws_client.discover_regional_stacks()
            errors: list[dict[str, str]] = []
            for stack_region in stacks:
                try:
                    region_jobs = self._query_jobs_in_region(stack_region, namespace, status, limit)
                    jobs.extend(region_jobs)
                except Exception as e:
                    # Returning the others alone would pass the region off as empty.
                    errors.append({"region": stack_region, "error": str(e)})
            if errors:
                raise JobsReadError(jobs, errors)
        elif region:
            jobs = self._query_jobs_in_region(region, namespace, status, limit)
        else:
            # Use default region
            jobs = self._query_jobs_in_region(self.config.default_region, namespace, status, limit)

        return jobs

    def _query_jobs_in_region(
        self,
        region: str,
        namespace: str | None,
        status: str | None,
        limit: int | None = None,
    ) -> list[JobInfo]:
        """Query jobs in a specific region, following pages up to *limit*.

        ``GET /api/v1/jobs`` is offset-paginated (at most
        :data:`JOBS_PAGE_MAX` per page, ``has_more`` while jobs remain).
        Pages are requested until *limit* jobs are read, the API reports no
        more, or the offset reaches the reported ``total``; with *limit*
        None every page is read.

        A failed read raises. Returning an empty list here would tell the
        caller the region has no jobs when it was never read, and a
        single-region ``gco jobs list`` would print "No results" and exit 0
        on a 403. The all-regions fan-out in :meth:`list_jobs` catches the
        error per region, reads the others, and raises :class:`JobsReadError`.
        """
        jobs: list[JobInfo] = []
        offset = 0
        while limit is None or len(jobs) < limit:
            page_size = JOBS_PAGE_MAX if limit is None else min(limit - len(jobs), JOBS_PAGE_MAX)
            response = self._aws_client.get_jobs(
                region=region,
                namespace=namespace,
                status=status,
                limit=page_size,
                offset=offset,
            )
            page = response.get("jobs") or []
            jobs.extend(self._parse_job_info(job_data, region) for job_data in page)
            offset += len(page)
            total = response.get("total")
            if (
                not page
                or not response.get("has_more")
                or (isinstance(total, int) and offset >= total)
            ):
                break
        return jobs if limit is None else jobs[:limit]

    def _parse_job_info(self, job_data: dict[str, Any], region: str) -> JobInfo:
        """Parse job data into JobInfo object."""
        return parse_job_info(job_data, region)

    def get_job(self, job_name: str, namespace: str, region: str | None = None) -> JobInfo | None:
        """
        Get detailed information about a specific job.

        A name the batch Job endpoint does not know (404) is retried as a
        Kubeflow TrainJob through the generic manifests endpoint, so
        ``gco jobs get`` / ``gco jobs submit --wait`` work unchanged for
        TrainJobs.

        ``None`` means the API confirmed the job does not exist (HTTP 404 on
        the batch lookup, and 404 on the TrainJob lookup or a 403 saying the
        deployment admits no TrainJobs). Any other failure — an unreachable
        regional API bridge, an auth error, a 5xx, on either lookup —
        propagates to the caller so it is never misreported as "not found"
        (see issue #258).

        Args:
            job_name: Name of the job
            namespace: Namespace of the job
            region: Region where the job is running

        Returns:
            JobInfo, or None if the API confirmed the job does not exist

        Raises:
            RuntimeError: If the regional API bridge is unreachable or the
                request fails for reasons other than the job being absent
            requests.exceptions.HTTPError: For non-404 HTTP responses
        """
        target_region = region or self.config.default_region
        try:
            response = self._aws_client.get_job_details(
                job_name=job_name, namespace=namespace, region=target_region
            )
            return self._parse_job_info(response, target_region)
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                # The batch Job endpoint confirmed the name is unknown; the
                # job may still exist as a Kubeflow TrainJob.
                trainjob = self._get_trainjob_info(job_name, namespace, target_region)
                if trainjob is not None:
                    return trainjob
                logger.debug("Job %s not found in %s/%s", job_name, target_region, namespace)
                return None
            # Non-404 responses (401/403/5xx) do not mean the job is absent.
            # Surface the real failure instead of collapsing it into None,
            # which the CLI would render as "not found".
            raise

    def _get_trainjob_info(self, job_name: str, namespace: str, region: str) -> JobInfo | None:
        """Fetch a TrainJob through the generic manifests endpoint, or None.

        None only when the API answers that there is no TrainJob to see:
        404 (no such TrainJob) or 403 (the deployment's policy does not admit
        the TrainJob kind, so none can exist). Any other failure (a 5xx,
        throttling, an unreachable regional bridge) propagates, so get_job
        never reports a job it could not read as "not found".
        """
        try:
            response = self._aws_client.call_api(
                "GET",
                f"/api/v1/manifests/{api_path_segment(namespace)}/{api_path_segment(job_name)}",
                region=region,
                params={"api_version": TRAINJOB_API_VERSION, "kind": "TrainJob"},
            )
        except APIRequestError as e:
            if e.status_code not in (403, 404):
                raise
            logger.debug("No TrainJob %s in %s/%s: %s", job_name, region, namespace, e)
            return None
        resource = response.get("resource") or {}
        if not resource.get("exists", False):
            return None
        info = self._parse_trainjob_info(resource, region)
        self._attach_trainjob_scheduling(info, job_name, namespace, region)
        return info

    def _attach_trainjob_scheduling(
        self, info: JobInfo, job_name: str, namespace: str, region: str
    ) -> None:
        """Fill in node placement for a TrainJob from its child Job's pods.

        The manifests endpoint that resolves a TrainJob knows nothing about
        pods, so placement comes from the child Job ``<name>-node-0`` whose
        indexed pods are the node ranks (same convention the log fetch uses).
        Best effort: a TrainJob with no pods yet, or a bridge too old to report
        placement, simply leaves the fields unset.
        """
        try:
            response = self._aws_client.get_job_pods(f"{job_name}-node-0", namespace, region)
        except Exception as exc:
            logger.debug("No node placement available for TrainJob %s: %s", job_name, exc)
            return

        scheduling = _extract_scheduling(response if isinstance(response, dict) else {})
        for attr, value in scheduling.items():
            setattr(info, attr, value)
        # The pods are the child Job's, and so are the records of how they ended.
        terminations = response.get("pod_terminations") if isinstance(response, dict) else None
        if isinstance(terminations, dict):
            info.pod_terminations = terminations

    def _parse_trainjob_info(self, resource: dict[str, Any], region: str) -> JobInfo:
        """Map a TrainJob resource payload onto JobInfo.

        TrainJob status carries ``conditions`` (terminal types ``Complete`` /
        ``Failed``, same strings as batch Jobs) plus per-child-Job counts in
        ``jobsStatus``; there is no ``startTime``/``completionTime``, so the
        terminal condition's ``lastTransitionTime`` stands in for completion.
        That condition is reported as ``terminal_condition``, as for a batch
        Job. A TrainJob's spec has no ``backoffLimit``, so ``backoff_limit``
        stays None.
        """
        metadata = resource.get("metadata", {}) or {}
        status_data = resource.get("status", {}) or {}
        spec = resource.get("spec", {}) or {}

        job_status = "pending"
        completion_time = None
        for condition in status_data.get("conditions", []) or []:
            if condition.get("status") != "True":
                continue
            if condition.get("type") == "Complete":
                job_status = "succeeded"
            elif condition.get("type") == "Failed":
                job_status = "failed"
            else:
                continue
            if condition.get("lastTransitionTime"):
                completion_time = datetime.fromisoformat(
                    condition["lastTransitionTime"].replace("Z", "+00:00")
                )
            break

        active = succeeded = failed = 0
        for child in status_data.get("jobsStatus", []) or []:
            active += child.get("active", 0) or 0
            succeeded += child.get("succeeded", 0) or 0
            failed += child.get("failed", 0) or 0
        if job_status == "pending" and active > 0:
            job_status = "running"

        created_time = None
        if metadata.get("creationTimestamp"):
            created_time = datetime.fromisoformat(
                metadata["creationTimestamp"].replace("Z", "+00:00")
            )

        trainer = spec.get("trainer", {}) or {}
        try:
            num_nodes = max(1, int(trainer.get("numNodes") or 1))
        except TypeError, ValueError:
            num_nodes = 1

        return JobInfo(
            name=metadata.get("name", ""),
            namespace=metadata.get("namespace", "default"),
            region=region,
            status=job_status,
            created_time=created_time,
            # TrainJob status reports no startTime; leave it unset rather
            # than fabricating one from creation time.
            completion_time=completion_time,
            active_pods=active,
            succeeded_pods=succeeded,
            failed_pods=failed,
            terminal_condition=terminal_condition(status_data),
            parallelism=num_nodes,
            completions=num_nodes,
            labels=metadata.get("labels", {}) or {},
            image_refs=sorted({trainer["image"]} if trainer.get("image") else set()),
        )

    def get_job_logs(
        self,
        job_name: str,
        namespace: str,
        region: str | None = None,
        tail_lines: int = 100,
        follow: bool = False,
        since_hours: int = 24,
        node: int = 0,
        container: str | None = None,
    ) -> str:
        """
        Get logs from a job.

        Tries the Kubernetes API first (via the GCO API). A name the batch
        Job endpoint does not know is retried as a Kubeflow TrainJob: the
        torch runtime runs the whole job as one child Job named
        ``<name>-node-0`` whose indexed pods are the node ranks, so the
        rank-``node`` pod's logs are fetched (rank 0 by default). If the pod
        is no longer available (completed/deleted), falls back to CloudWatch
        Logs where Container Insights stores application logs.

        Args:
            job_name: Name of the job
            namespace: Namespace of the job
            region: Region where the job is running
            tail_lines: Number of lines to return
            follow: Stream logs (not implemented yet)
            since_hours: Hours to look back in CloudWatch (default 24)
            node: Node rank to fetch for a distributed TrainJob (default 0)
            container: Container to read in a multi-container pod. None
                reads the pod's first container from the API, and every
                container of the job's pods from CloudWatch

        Returns:
            Log content as string
        """
        if follow:
            raise NotImplementedError("Log streaming not yet implemented")

        target_region = region or self.config.default_region

        try:
            return self._aws_client.get_job_logs(
                job_name=job_name,
                namespace=namespace,
                region=target_region,
                tail_lines=tail_lines,
                container=container,
            )
        except RuntimeError as e:
            error_msg = str(e)
            lowered = error_msg.lower()
            # An unknown batch Job name may be a TrainJob; its pods run
            # under the JobSet child Job instead.
            if "not found" in lowered:
                try:
                    return self._get_trainjob_node_logs(
                        job_name=job_name,
                        namespace=namespace,
                        region=target_region,
                        node=node,
                        tail_lines=tail_lines,
                        container=container,
                    )
                except Exception as tj_err:
                    logger.debug("TrainJob logs fallback failed: %s", tj_err)
            # If the pod is gone or pending, or its node can no longer serve
            # its log (the API's NODE_CANNOT_SERVE_LOGS and POD_LOG_READ_TIMED_OUT
            # answers in gco/services/api_routes/jobs.py), try CloudWatch
            if any(
                hint in lowered
                for hint in [
                    "not found",
                    "pending",
                    "no pods",
                    "terminated",
                    "completed",
                    "no longer on its node",
                    "could not read the pod's log from its node",
                ]
            ):
                logger.info("Pod not available, falling back to CloudWatch Logs")
                try:
                    return self._get_cloudwatch_logs(
                        job_name=job_name,
                        namespace=namespace,
                        region=target_region,
                        tail_lines=tail_lines,
                        since_hours=since_hours,
                        container=container,
                        node=node,
                    )
                except Exception as cw_err:
                    logger.debug("CloudWatch fallback failed: %s", cw_err)
                    raise RuntimeError(
                        f"{error_msg}\n\n"
                        f"CloudWatch Logs fallback also failed: {cw_err}\n"
                        f"Tip: Container logs appear in CloudWatch within a few minutes. "
                        f"If the job just finished, try again shortly."
                    ) from e
            raise

    def _get_trainjob_node_logs(
        self,
        job_name: str,
        namespace: str,
        region: str,
        node: int,
        tail_lines: int,
        container: str | None = None,
    ) -> str:
        """Fetch logs from the rank-``node`` pod of a TrainJob.

        The shipped torch-distributed runtime materializes a TrainJob as a
        JobSet with a single replicated Job ``<name>-node-0`` running
        ``numNodes`` indexed pods; the completion index is the node rank
        (``PET_NODE_RANK``). Raises if no rank-``node`` pod exists.
        """
        child_job = f"{job_name}-node-0"
        pods_response = self._aws_client.get_job_pods(child_job, namespace, region)
        pods = pods_response.get("pods", []) or []
        if not pods:
            raise RuntimeError(f"no pods found for TrainJob child job '{child_job}'")

        target_pod = None
        for pod in pods:
            metadata = pod.get("metadata", {}) or {}
            labels = metadata.get("labels", {}) or {}
            if labels.get("batch.kubernetes.io/job-completion-index") == str(node):
                target_pod = metadata.get("name")
                break
        if target_pod is None:
            # Older control planes may omit the index label; fall back to the
            # deterministic indexed-pod name prefix '<child>-<index>-'.
            prefix = f"{child_job}-{node}-"
            for pod in pods:
                pod_name = (pod.get("metadata", {}) or {}).get("name", "")
                if pod_name.startswith(prefix):
                    target_pod = pod_name
                    break
        if target_pod is None:
            raise RuntimeError(
                f"no rank-{node} pod found for TrainJob '{job_name}' "
                f"({len(pods)} pod(s) under child job '{child_job}'); "
                f"list them with: gco jobs pods {child_job} -n {namespace} -r {region}"
            )

        logger.info(
            "Job '%s' resolved as TrainJob; fetching logs from rank-%d pod '%s'",
            job_name,
            node,
            target_pod,
        )
        response = self._aws_client.get_pod_logs(
            job_name=child_job,
            pod_name=target_pod,
            namespace=namespace,
            region=region,
            tail_lines=tail_lines,
            container=container,
        )
        return str(response.get("logs", ""))

    def _get_cloudwatch_logs(
        self,
        job_name: str,
        namespace: str,
        region: str,
        tail_lines: int = 100,
        since_hours: int = 24,
        container: str | None = None,
        node: int = 0,
    ) -> str:
        """
        Fetch job logs from CloudWatch Logs (Container Insights).

        The CloudWatch Observability addon ships container stdout/stderr to:
          /aws/containerinsights/{cluster_name}/application

        Only the streams of this job's pods in *namespace* are read (see
        :func:`job_log_stream_regex`), and the newest *tail_lines* lines are
        returned oldest-first, like ``kubectl logs --tail``.

        Args:
            job_name: Name of the job (its pods' log streams are matched)
            namespace: Namespace of the job
            region: AWS region
            tail_lines: Number of log lines to return (the most recent)
            since_hours: Hours to look back (default 24)
            container: Read only this container's stream; None reads all
            node: TrainJob node rank whose child-Job pod is matched

        Returns:
            Log content as string
        """
        stream_regex = job_log_stream_regex(job_name, namespace, container, node)
        cluster_name = f"{self.config.project_name}-{region}"
        log_group = f"/aws/containerinsights/{cluster_name}/application"

        logs_client = self._aws_client._session.client("logs", region_name=region)

        import time

        now = int(time.time())
        start_time = now - (since_hours * 3600)

        # Sort newest-first so ``limit`` keeps the most recent lines; the
        # rows are put back in time order below.
        query = (
            f"fields @timestamp, @message "
            f"| filter @logStream like /{stream_regex}/ "
            f"| sort @timestamp desc "
            f"| limit {tail_lines}"
        )

        start_query = logs_client.start_query(
            logGroupName=log_group,
            startTime=start_time,
            endTime=now,
            queryString=query,
        )
        query_id = start_query["queryId"]

        # Poll for results (CloudWatch Insights is async)
        result = None
        for _ in range(30):  # up to 30 seconds
            time.sleep(1)
            result = logs_client.get_query_results(queryId=query_id)
            if result["status"] in ("Complete", "Failed", "Cancelled"):
                break

        if result is None or result["status"] != "Complete":
            status = result["status"] if result else "unknown"
            raise RuntimeError(
                f"CloudWatch Logs query did not complete (status: {status}). Try again in a moment."
            )

        if not result["results"]:
            raise RuntimeError(
                f"No logs found in CloudWatch for job '{job_name}' "
                f"in the last {since_hours} hours (log group: {log_group}). "
                f"Logs may take 1-2 minutes to appear after a pod runs. "
                f"Use --since to search further back, or check the job name "
                f"with: gco jobs list -r {region}"
            )

        # Extract log messages from results.
        # CloudWatch Container Insights wraps logs in a JSON envelope:
        #   {"time":"...","stream":"stdout","log":"actual message","kubernetes":{...}}
        # We parse out the "log" field for clean output, falling back to the
        # raw message if it's not JSON.
        import json as _json

        lines = []
        for row in reversed(result["results"]):
            for entry in row:
                if entry["field"] == "@message":
                    raw = entry["value"].rstrip()
                    try:
                        parsed = _json.loads(raw)
                        message = parsed.get("log", raw) if isinstance(parsed, dict) else raw
                        lines.append(message.rstrip() if isinstance(message, str) else raw)
                    except ValueError, TypeError:
                        lines.append(raw)
                    break

        header = f"[CloudWatch Logs — {log_group}]\n"
        return header + "\n".join(lines)

    def delete_job(
        self,
        job_name: str,
        namespace: str,
        region: str | None = None,
        expected_uid: str | None = None,
    ) -> dict[str, Any]:
        """
        Delete a job.

        A name the batch Job endpoint does not know (404) is retried as a
        Kubeflow TrainJob through the generic manifests endpoint. Deleting
        the TrainJob cascades to its JobSet, child Jobs, and pods via owner
        references. With no TrainJob either, the batch 404 is raised; a
        TrainJob delete that fails raises its own error. ``expected_uid`` (a
        batch-Job concurrency guard) is not supported on the TrainJob path.

        Args:
            job_name: Name of the job
            namespace: Namespace of the job
            region: Region where the job is running

        Returns:
            Deletion result
        """
        target_region = region or self.config.default_region
        try:
            return self._aws_client.delete_job(
                job_name=job_name,
                namespace=namespace,
                region=target_region,
                expected_uid=expected_uid,
            )
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                trainjob_result = self._delete_trainjob(job_name, namespace, target_region)
                if trainjob_result is not None:
                    return trainjob_result
            raise

    def _delete_trainjob(self, job_name: str, namespace: str, region: str) -> dict[str, Any] | None:
        """Delete a TrainJob via the manifests endpoint, or None if there is none.

        None only when the API answers that there is no TrainJob to delete:
        the route reports a missing one as a 200 whose resource status is
        ``unchanged`` ("not found"), and a 403 or 404 means the deployment
        admits no TrainJob there, so none can exist (the rule
        :meth:`_get_trainjob_info` uses). The caller then surfaces the batch
        Job's 404, the right error for a typo'd name. Any other failure (a
        delete the cluster refused, a 5xx) propagates, so a TrainJob that
        could not be deleted is never reported as "not found".
        """
        try:
            result: dict[str, Any] = self._aws_client.call_api(
                "DELETE",
                f"/api/v1/manifests/{api_path_segment(namespace)}/{api_path_segment(job_name)}",
                region=region,
                params={"api_version": TRAINJOB_API_VERSION, "kind": "TrainJob"},
            )
        except APIRequestError as e:
            if e.status_code not in (403, 404):
                raise
            logger.debug("No TrainJob %s to delete in %s/%s: %s", job_name, region, namespace, e)
            return None
        resource = result.get("resource") or {}
        if resource.get("status") == "unchanged":
            logger.debug("No TrainJob %s to delete in %s/%s", job_name, region, namespace)
            return None
        return result

    def wait_for_job(
        self,
        job_name: str,
        namespace: str,
        region: str | None = None,
        timeout_seconds: int = 3600,
        poll_interval: int = 10,
        progress_callback: Callable[[JobInfo, int], None] | None = None,
    ) -> JobInfo:
        """
        Wait for a job to complete with progress reporting.

        Args:
            job_name: Name of the job
            namespace: Namespace of the job
            region: Region where the job is running
            timeout_seconds: Maximum time to wait
            poll_interval: Seconds between status checks
            progress_callback: Optional callable(JobInfo, elapsed_seconds) for progress updates.
                If None, a default stderr progress line is printed.

        Returns:
            Final JobInfo

        Raises:
            TimeoutError: If job doesn't complete within timeout
        """
        import sys
        import time

        start_time = time.time()

        while True:
            job = self.get_job(job_name, namespace, region)

            if job is None:
                raise ValueError(f"Job {job_name} not found in namespace {namespace}")

            elapsed = time.time() - start_time
            elapsed_str = _format_duration(int(elapsed))

            if job.is_complete:
                # Clear the progress line and return
                sys.stderr.write("\r\033[K")
                sys.stderr.flush()
                return job

            # Build progress message
            pods_info = (
                f"{job.active_pods} active, {job.succeeded_pods}/{job.completions} succeeded"
            )
            if job.failed_pods:
                pods_info += f", {job.failed_pods} failed"

            status_line = f"  ⏳ {job.status.capitalize()} — {pods_info} — {elapsed_str} elapsed"

            if progress_callback:
                progress_callback(job, int(elapsed))
            else:
                # Overwrite the same line on stderr
                sys.stderr.write(f"\r\033[K{status_line}")
                sys.stderr.flush()

            if elapsed >= timeout_seconds:
                sys.stderr.write("\r\033[K")
                sys.stderr.flush()
                raise TimeoutError(
                    f"Job {job_name} did not complete within {timeout_seconds} seconds "
                    f"(last status: {job.status}, pods: {pods_info})"
                )

            time.sleep(poll_interval)  # nosemgrep: arbitrary-sleep - intentional polling delay

    def submit_job_sqs(
        self,
        manifests: str | list[dict[str, Any]],
        region: str,
        namespace: str | None = None,
        labels: dict[str, str] | None = None,
        priority: int = 0,
        sandbox: str | None = None,
        keep_warm: bool = False,
        local_zone: str | None = None,
        allow_local_zones: bool = False,
    ) -> dict[str, Any]:
        """
        Submit a job to a regional SQS queue for processing.

        This is the recommended way to submit jobs as it:
        - Decouples submission from processing
        - Enables KEDA-based autoscaling
        - Provides better fault tolerance

        Args:
            manifests: Path to manifest file/directory or list of manifest dicts
            region: Target region for job submission (required)
            namespace: Fallback namespace for manifests that don't declare
                their own (default: ``config.default_namespace``). Each
                manifest's ``metadata.namespace`` is filled in only if
                missing — existing values are preserved so users who've
                declared a target namespace in the manifest can rely on it
                reaching the queue processor untouched. Server-side
                validation enforces the allowlist.
            labels: Additional labels to add to manifests
            priority: Job priority (higher = more important)
            sandbox: Run every pod in an AWS Nitro Sandbox of this mode
                (``gco.job_admission.SANDBOX_MODES``)
            keep_warm: Run on the keep-warm GPU pool
                (``gco.job_admission.apply_keep_warm``)
            local_zone: Pin every pod to this Local Zone, or
            allow_local_zones: let pods overflow into the Region's Local Zones
                (``gco.local_zones.apply_local_zone_placement``)

        Returns:
            Submission result dictionary with message_id and queue info
        """
        import boto3

        # Load manifests if path provided
        manifest_list = self.load_manifests(manifests) if isinstance(manifests, str) else manifests

        # Apply the explicit or configured namespace as a fallback only —
        # preserve any namespace the manifest declared itself. The same rule
        # as submit_job: without it a manifest that names no namespace ran in
        # the consumer's hard-coded gco-jobs, ignoring GCO_DEFAULT_NAMESPACE.
        effective_namespace = namespace or self.config.default_namespace
        for manifest in manifest_list:
            if "metadata" not in manifest:
                manifest["metadata"] = {}
            manifest["metadata"].setdefault("namespace", effective_namespace)

        # Apply additional labels
        if labels:
            for manifest in manifest_list:
                # The namespace loop above already gave every manifest metadata.
                if "labels" not in manifest["metadata"]:
                    manifest["metadata"]["labels"] = {}
                manifest["metadata"]["labels"].update(labels)

        if sandbox:
            apply_sandbox(manifest_list, sandbox)
        if keep_warm:
            apply_keep_warm(manifest_list)
        apply_local_zone_placement(
            manifest_list, local_zone=local_zone, allow_local_zones=allow_local_zones
        )

        # Get queue URL from stack
        stack = self._aws_client.get_regional_stack(region)
        if not stack:
            raise ValueError(f"No GCO stack found in region {region}")

        # Get queue URL from CloudFormation outputs
        cfn = boto3.client("cloudformation", region_name=region)
        response = cfn.describe_stacks(StackName=stack.stack_name)
        outputs = {
            o["OutputKey"]: o["OutputValue"] for o in response["Stacks"][0].get("Outputs", [])
        }
        queue_url = outputs.get("JobQueueUrl")

        if not queue_url:
            raise ValueError(f"Job queue not found in stack {stack.stack_name}")

        # Build the envelope through the shared protocol module, which the
        # in-cluster consumer and the CI end-to-end test also import, so the
        # producer cannot drift from the reader. Its informational namespace
        # is the first manifest's, now always set, so it names where the job
        # actually runs.
        message = build_job_message(manifest_list, priority=priority)

        # Send to SQS
        sqs = boto3.client("sqs", region_name=region)
        response = sqs.send_message(
            QueueUrl=queue_url,
            MessageBody=message.json(),
            MessageAttributes=message.attributes,
        )

        # Get job name from first manifest
        job_name = None
        for manifest in manifest_list:
            if manifest.get("kind") == "Job":
                job_name = manifest.get("metadata", {}).get("name")
                break

        return {
            "status": "queued",
            "method": "sqs",
            "message_id": response["MessageId"],
            "job_id": message.job_id,
            "job_name": job_name,
            "queue_url": queue_url,
            "region": region,
            "namespace": message.namespace,
            "priority": priority,
        }

    def get_queue_status(self, region: str) -> dict[str, Any]:
        """
        Get the status of the job queue in a region.

        Args:
            region: AWS region

        Returns:
            Queue status including message counts
        """
        import boto3

        stack = self._aws_client.get_regional_stack(region)
        if not stack:
            raise ValueError(f"No GCO stack found in region {region}")

        # Get queue URLs from CloudFormation outputs
        cfn = boto3.client("cloudformation", region_name=region)
        response = cfn.describe_stacks(StackName=stack.stack_name)
        outputs = {
            o["OutputKey"]: o["OutputValue"] for o in response["Stacks"][0].get("Outputs", [])
        }

        queue_url = outputs.get("JobQueueUrl")
        dlq_url = outputs.get("JobDlqUrl")

        if not queue_url:
            raise ValueError(f"Job queue not found in stack {stack.stack_name}")

        sqs = boto3.client("sqs", region_name=region)

        # Get main queue attributes
        queue_attrs = sqs.get_queue_attributes(
            QueueUrl=queue_url,
            AttributeNames=[
                "ApproximateNumberOfMessages",
                "ApproximateNumberOfMessagesNotVisible",
                "ApproximateNumberOfMessagesDelayed",
            ],
        )["Attributes"]

        result = {
            "region": region,
            "queue_url": queue_url,
            "messages_available": int(queue_attrs.get("ApproximateNumberOfMessages", 0)),
            "messages_in_flight": int(queue_attrs.get("ApproximateNumberOfMessagesNotVisible", 0)),
            "messages_delayed": int(queue_attrs.get("ApproximateNumberOfMessagesDelayed", 0)),
        }

        # Get DLQ attributes if available
        if dlq_url:
            dlq_attrs = sqs.get_queue_attributes(
                QueueUrl=dlq_url,
                AttributeNames=["ApproximateNumberOfMessages"],
            )["Attributes"]
            result["dlq_url"] = dlq_url
            result["dlq_messages"] = int(dlq_attrs.get("ApproximateNumberOfMessages", 0))

        return result

    def list_jobs_global(
        self,
        namespace: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """
        List jobs across all regions via the global API endpoint.

        This uses the cross-region aggregator Lambda to query all regional
        clusters in parallel and return a unified view.

        Args:
            namespace: Filter by namespace
            status: Filter by status
            limit: Maximum jobs to return

        Returns:
            Aggregated job list with region information
        """
        return self._aws_client.get_global_jobs(
            namespace=namespace,
            status=status,
            limit=limit,
        )

    def get_global_health(self) -> dict[str, Any]:
        """
        Get health status across all regions.

        Returns:
            Aggregated health status from all regional clusters
        """
        return self._aws_client.get_global_health()

    def get_global_status(self) -> dict[str, Any]:
        """
        Get cluster status across all regions.

        Returns:
            Aggregated status from all regional clusters
        """
        return self._aws_client.get_global_status()

    def bulk_delete_global(
        self,
        namespace: str | None = None,
        status: str | None = None,
        older_than_days: int | None = None,
        label_selector: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """
        Bulk delete jobs across all regions.

        Args:
            namespace: Filter by namespace
            status: Filter by status
            older_than_days: Delete jobs older than N days
            label_selector: Kubernetes label selector
            dry_run: If True, only return what would be deleted

        Returns:
            Deletion results from all regions
        """
        return self._aws_client.bulk_delete_global(
            namespace=namespace,
            status=status,
            older_than_days=older_than_days,
            label_selector=label_selector,
            dry_run=dry_run,
        )

    def get_job_events(
        self,
        job_name: str,
        namespace: str,
        region: str | None = None,
    ) -> dict[str, Any]:
        """
        Get Kubernetes events for a job.

        Args:
            job_name: Name of the job
            namespace: Namespace of the job
            region: Region where the job is running

        Returns:
            Events related to the job
        """
        return self._aws_client.get_job_events(
            job_name=job_name,
            namespace=namespace,
            region=region or self.config.default_region,
        )

    def get_job_pods(
        self,
        job_name: str,
        namespace: str,
        region: str | None = None,
    ) -> dict[str, Any]:
        """
        Get pods for a job.

        Args:
            job_name: Name of the job
            namespace: Namespace of the job
            region: Region where the job is running

        Returns:
            Pod details for the job
        """
        return self._aws_client.get_job_pods(
            job_name=job_name,
            namespace=namespace,
            region=region or self.config.default_region,
        )

    def get_pod_logs(
        self,
        job_name: str,
        pod_name: str,
        namespace: str,
        region: str | None = None,
        tail_lines: int = 100,
        container: str | None = None,
    ) -> dict[str, Any]:
        """
        Get logs from a specific pod of a job.

        Args:
            job_name: Name of the job
            pod_name: Name of the pod
            namespace: Namespace of the job
            region: Region where the job is running
            tail_lines: Number of lines to return
            container: Container name (for multi-container pods)

        Returns:
            Pod logs response
        """
        return self._aws_client.get_pod_logs(
            job_name=job_name,
            pod_name=pod_name,
            namespace=namespace,
            region=region or self.config.default_region,
            tail_lines=tail_lines,
            container=container,
        )

    def get_job_metrics(
        self,
        job_name: str,
        namespace: str,
        region: str | None = None,
    ) -> dict[str, Any]:
        """
        Get resource metrics for a job.

        Args:
            job_name: Name of the job
            namespace: Namespace of the job
            region: Region where the job is running

        Returns:
            Resource usage metrics for the job's pods
        """
        return self._aws_client.get_job_metrics(
            job_name=job_name,
            namespace=namespace,
            region=region or self.config.default_region,
        )

    def retry_job(
        self,
        job_name: str,
        namespace: str,
        region: str | None = None,
    ) -> dict[str, Any]:
        """
        Retry a failed job.

        Creates a new job from the failed job's spec with a new name.

        Args:
            job_name: Name of the failed job
            namespace: Namespace of the job
            region: Region where the job is running

        Returns:
            Result with new job name
        """
        return self._aws_client.retry_job(
            job_name=job_name,
            namespace=namespace,
            region=region or self.config.default_region,
        )

    def bulk_delete_jobs(
        self,
        namespace: str | None = None,
        status: str | None = None,
        older_than_days: int | None = None,
        label_selector: str | None = None,
        region: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """
        Bulk delete jobs in a region.

        Args:
            namespace: Filter by namespace
            status: Filter by status
            older_than_days: Delete jobs older than N days
            label_selector: Kubernetes label selector
            region: Target region
            dry_run: If True, only return what would be deleted

        Returns:
            Deletion results
        """
        return self._aws_client.bulk_delete_jobs(
            namespace=namespace,
            status=status,
            older_than_days=older_than_days,
            label_selector=label_selector,
            region=region or self.config.default_region,
            dry_run=dry_run,
        )


def get_job_manager(config: GCOConfig | None = None) -> JobManager:
    """Get a configured job manager instance."""
    return JobManager(config)
