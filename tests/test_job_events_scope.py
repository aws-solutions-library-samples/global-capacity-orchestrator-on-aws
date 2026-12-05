"""The widened `GET /api/v1/jobs/.../events` read
(`gco.services.api_shared._collect_job_events`), modeled on a live Spot
reclamation: the evicted pod's events are still returned after the pod is
deleted (recovered from the Job's `Created pod:` records and the Job
controller's pod-name shape, Indexed or plain), the Node and NodeClaim events
behind it (`SpotInterrupted`, `TerminatingOnInterruption`) are read from the
`default` namespace with exact field selectors, nodes are resolved from
`spec.nodeName`, the scheduler's `Scheduled` record, the kubelet's
`source.host` and Karpenter's `Nominated` record, NodeClaims from
`status.nodeName` and `Nominated`, and every best-effort lookup that fails (Job
read, NodeClaim listing, a refused Node / NodeClaim event read) lands in
`scope.errors` as the HTTP status with its standard phrase, or the exception's
class name, never exception text (the CodeQL py/stack-trace-exposure shape),
while the required reads still raise. The namespace's pod events are read 500
a page and reduced to the Job's page by page: the same answer as one unpaged
list, other Jobs' events freed before a later page is read, and a failed page
failing the read. Also the route wiring and a foreign pod in the same
namespace staying out.

The gap this closes, observed live on a Spot reclamation: the Job's own events
and its live pods' events never say why a node went away. Karpenter / EKS Auto
Mode publish that on the Node and the NodeClaim (SpotInterrupted,
InstanceTerminating, DisruptionTerminating), the pod only gets "Evicted pod:
Forceful Termination", and once the eviction deletes the pod, listing events
for pods that still exist drops even that. The collector therefore covers
every pod the Job has had within the event TTL, the nodes those pods ran on,
and the NodeClaims behind the nodes, and reports what it covered and what it
could not resolve.

The fakes here answer ``list_namespaced_event`` by field selector the way the
apiserver does, so the tests pin the exact selectors and the ``default``
namespace the cluster-scoped reads must use.
"""

from __future__ import annotations

import gc
import json
import re
import weakref
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from kubernetes.client.rest import ApiException

from gco.services.api_shared import (
    CLUSTER_SCOPED_EVENT_NAMESPACE,
    _collect_job_events,
    _event_sort_key,
    _job_pod_name_pattern,
    _nodeclaims_for_nodes,
)

JOB = "trainer"
NAMESPACE = "gco-jobs"
T0 = datetime(2026, 11, 15, 9, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 11, 15, 10, 0, 0, tzinfo=UTC)
T2 = datetime(2026, 11, 15, 10, 0, 5, tzinfo=UTC)
T3 = datetime(2026, 11, 15, 10, 1, 0, tzinfo=UTC)


def _event(
    kind: str,
    name: str,
    reason: str,
    message: str,
    *,
    host: str | None = None,
    last: datetime | None = None,
    event_time: datetime | None = None,
    event_type: str = "Normal",
    namespace: str | None = NAMESPACE,
) -> SimpleNamespace:
    return SimpleNamespace(
        type=event_type,
        reason=reason,
        message=message,
        count=1,
        first_timestamp=last,
        last_timestamp=last,
        event_time=event_time,
        source=SimpleNamespace(component="kubelet" if host else "controller", host=host),
        involved_object=SimpleNamespace(kind=kind, name=name, namespace=namespace),
    )


def _pod(name: str, node: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name), spec=SimpleNamespace(node_name=node)
    )


def _items(values: list[Any]) -> SimpleNamespace:
    return SimpleNamespace(items=list(values))


def _page(values: list[Any], limit: int | None, token: str | None) -> SimpleNamespace:
    """``values`` as the apiserver pages a list: ``limit`` items from where ``token`` points.

    The continue token here is the offset of the next item; the last page has none.
    """
    start = int(token) if token else 0
    end = len(values) if limit is None else min(start + limit, len(values))
    following = str(end) if end < len(values) else None
    return SimpleNamespace(items=values[start:end], metadata=SimpleNamespace(_continue=following))


class FakeCoreV1:
    """Answers event listings by field selector, like the apiserver, a page at a time when asked."""

    _RELATED = re.compile(r"^involvedObject\.kind=(\w+),involvedObject\.name=(.+)$")

    def __init__(
        self,
        *,
        job_events: list[Any],
        pods: list[Any],
        pod_events: list[Any],
        related: dict[tuple[str, str], Any] | None = None,
        paginate: bool = True,
        page_error: Exception | None = None,
    ) -> None:
        self.job_events = job_events
        self.pods = pods
        self.pod_events = pod_events
        self.related = related or {}
        # An apiserver may ignore ``limit`` and answer with the whole list.
        self.paginate = paginate
        # Raised when a page after the first of the pod events is asked for.
        self.page_error = page_error
        self.event_calls: list[tuple[str, str]] = []
        # (limit, continue token) of each request for the namespace's pod events.
        self.pod_event_pages: list[tuple[int | None, str | None]] = []

    def list_namespaced_event(
        self,
        namespace: str,
        field_selector: str,
        *,
        limit: int | None = None,
        _continue: str | None = None,
    ) -> SimpleNamespace:
        self.event_calls.append((namespace, field_selector))
        if field_selector == f"involvedObject.name={JOB},involvedObject.kind=Job":
            assert namespace == NAMESPACE
            return _items(self.job_events)
        if field_selector == "involvedObject.kind=Pod":
            assert namespace == NAMESPACE
            self.pod_event_pages.append((limit, _continue))
            if _continue and self.page_error is not None:
                raise self.page_error
            if not self.paginate:
                return _items(self.pod_events)
            return _page(self.pod_events, limit, _continue)
        match = self._RELATED.match(field_selector)
        assert match, field_selector
        assert namespace == CLUSTER_SCOPED_EVENT_NAMESPACE
        answer = self.related.get((match.group(1), match.group(2)), [])
        if isinstance(answer, Exception):
            raise answer
        return _items(answer)

    def list_namespaced_pod(self, namespace: str, label_selector: str) -> SimpleNamespace:
        assert namespace == NAMESPACE
        assert label_selector == f"job-name={JOB}"
        return _items(self.pods)


def _batch(completion_mode: str | None = None) -> MagicMock:
    batch_v1 = MagicMock()
    batch_v1.read_namespaced_job.return_value = SimpleNamespace(
        spec=SimpleNamespace(completion_mode=completion_mode)
    )
    return batch_v1


def _custom(nodeclaims: list[dict[str, Any]] | Any) -> MagicMock:
    custom_objects = MagicMock()
    custom_objects.list_cluster_custom_object.return_value = (
        {"items": nodeclaims} if isinstance(nodeclaims, list) else nodeclaims
    )
    return custom_objects


def _collect(core_v1: FakeCoreV1, batch_v1: Any = None, custom_objects: Any = None) -> dict:
    return _collect_job_events(
        core_v1,
        batch_v1 if batch_v1 is not None else _batch(),
        custom_objects if custom_objects is not None else _custom([]),
        namespace=NAMESPACE,
        job_name=JOB,
    )


def _by_kind(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [e for e in events if e["involvedObject"]["kind"] == kind]


class TestSpotReclamationScenario:
    """The live incident: pod evicted, deleted, its node reclaimed, replacement running."""

    def _core(self, **overrides: Any) -> FakeCoreV1:
        job_events = [
            _event("Job", JOB, "SuccessfulCreate", "Created pod: trainer-abcde", last=T0),
            _event("Job", JOB, "SuccessfulCreate", "Created pod: trainer-fghij", last=T2),
        ]
        pods = [_pod("trainer-fghij", "i-0replacement")]
        pod_events = [
            # The deleted pod: scheduler (modeled with eventTime only), kubelet (source.host),
            # Karpenter's nomination, and the eviction with no cause.
            _event(
                "Pod",
                "trainer-abcde",
                "Scheduled",
                "Successfully assigned gco-jobs/trainer-abcde to i-0evicted",
                event_time=T0,
            ),
            _event("Pod", "trainer-abcde", "Started", "Started container main", host="i-0evicted"),
            _event(
                "Pod",
                "trainer-abcde",
                "Nominated",
                "Pod should schedule on: nodeclaim/gpu-abc12, node/i-0evicted",
                last=T0,
            ),
            _event("Pod", "trainer-abcde", "Evicted", "Evicted pod: Forceful Termination", last=T2),
            # The live replacement.
            _event(
                "Pod",
                "trainer-fghij",
                "Scheduled",
                "Successfully assigned gco-jobs/trainer-fghij to i-0replacement",
                event_time=T2,
            ),
            # Another job's pod in the same namespace: must stay out.
            _event("Pod", "other-job-abcde", "Started", "Started container main", host="i-0other"),
            # A pod event without a usable name: skipped, not a crash.
            SimpleNamespace(
                type="Normal",
                reason="Started",
                message="",
                count=1,
                first_timestamp=None,
                last_timestamp=None,
                event_time=None,
                source=None,
                involved_object=None,
            ),
        ]
        related = {
            ("Node", "i-0evicted"): [
                _event(
                    "Node",
                    "i-0evicted",
                    "SpotInterrupted",
                    "Spot interruption warning was triggered",
                    event_type="Warning",
                    last=T1,
                    namespace=None,
                ),
                _event(
                    "Node",
                    "i-0evicted",
                    "TerminatingOnInterruption",
                    "Interruption triggered termination for the Node",
                    event_type="Warning",
                    last=T1,
                    namespace=None,
                ),
            ],
            ("NodeClaim", "gpu-abc12"): [
                _event(
                    "NodeClaim",
                    "gpu-abc12",
                    "SpotInterrupted",
                    "Spot interruption warning was triggered",
                    event_type="Warning",
                    last=T1,
                    namespace=None,
                ),
            ],
            ("NodeClaim", "gpu-xyz34"): [
                _event(
                    "NodeClaim",
                    "gpu-xyz34",
                    "DisruptionLaunching",
                    "Launching NodeClaim: Underutilized",
                    last=T3,
                    namespace=None,
                ),
            ],
        }
        kwargs: dict[str, Any] = {
            "job_events": job_events,
            "pods": pods,
            "pod_events": pod_events,
            "related": related,
        }
        kwargs.update(overrides)
        return FakeCoreV1(**kwargs)

    def _nodeclaims(self) -> list[dict[str, Any]]:
        return [
            {"metadata": {"name": "gpu-xyz34"}, "status": {"nodeName": "i-0replacement"}},
            # The reclaimed node's NodeClaim is already gone from the listing;
            # only the Nominated record still names it.
            {"metadata": {"name": "gpu-unrelated"}, "status": {"nodeName": "i-0elsewhere"}},
            # Malformed entries the listing could carry: never a crash.
            {"metadata": {"name": "gpu-no-status"}},
            {"metadata": "not-a-dict", "status": {"nodeName": "i-0replacement"}},
            "not-a-dict",
        ]

    def test_returns_node_and_nodeclaim_events_behind_the_evicted_pod(self) -> None:
        core = self._core()
        result = _collect(core, custom_objects=_custom(self._nodeclaims()))
        events = result["events"]

        node_reasons = {e["reason"] for e in _by_kind(events, "Node")}
        assert node_reasons == {"SpotInterrupted", "TerminatingOnInterruption"}
        claim_events = _by_kind(events, "NodeClaim")
        assert {(e["involvedObject"]["name"], e["reason"]) for e in claim_events} == {
            ("gpu-abc12", "SpotInterrupted"),
            ("gpu-xyz34", "DisruptionLaunching"),
        }
        # Every event says what it is about, which is how a caller attributes it.
        assert all(e["involvedObject"]["kind"] for e in events)

    def test_returns_the_deleted_pods_events_and_says_the_pod_is_gone(self) -> None:
        result = _collect(self._core(), custom_objects=_custom(self._nodeclaims()))
        pod_events = _by_kind(result["events"], "Pod")
        names = {e["involvedObject"]["name"] for e in pod_events}
        assert names == {"trainer-abcde", "trainer-fghij"}, "foreign pod leaked in"
        assert any(e["message"] == "Evicted pod: Forceful Termination" for e in pod_events)
        assert result["scope"]["pods"] == ["trainer-abcde", "trainer-fghij"]
        assert result["scope"]["deleted_pods"] == ["trainer-abcde"]

    def test_resolves_nodes_and_nodeclaims_from_every_record_a_pod_left(self) -> None:
        result = _collect(self._core(), custom_objects=_custom(self._nodeclaims()))
        scope = result["scope"]
        # i-0evicted from the deleted pod's Scheduled / source.host / Nominated
        # records, i-0replacement from the live pod's spec.nodeName.
        assert scope["nodes"] == ["i-0evicted", "i-0replacement"]
        # gpu-abc12 from the Nominated record (NodeClaim already deleted),
        # gpu-xyz34 from the live NodeClaim listing by status.nodeName.
        assert scope["nodeclaims"] == ["gpu-abc12", "gpu-xyz34"]
        assert scope["errors"] == []

    def test_reads_cluster_scoped_events_from_the_default_namespace(self) -> None:
        core = self._core()
        _collect(core, custom_objects=_custom(self._nodeclaims()))
        related_calls = [
            (ns, sel) for ns, sel in core.event_calls if sel.startswith("involvedObject.kind=N")
        ]
        assert related_calls == [
            ("default", "involvedObject.kind=Node,involvedObject.name=i-0evicted"),
            ("default", "involvedObject.kind=Node,involvedObject.name=i-0replacement"),
            ("default", "involvedObject.kind=NodeClaim,involvedObject.name=gpu-abc12"),
            ("default", "involvedObject.kind=NodeClaim,involvedObject.name=gpu-xyz34"),
        ]
        # One listing of the namespace's pod events replaces the per-pod reads.
        assert core.event_calls.count((NAMESPACE, "involvedObject.kind=Pod")) == 1

    def test_events_are_newest_first_with_event_time_as_a_fallback(self) -> None:
        result = _collect(self._core(), custom_objects=_custom(self._nodeclaims()))
        keys = [_event_sort_key(e) for e in result["events"]]
        assert keys == sorted(keys, reverse=True)
        # An eventTime-only record is dated, not sorted to the end as an empty
        # key.
        scheduled = next(e for e in result["events"] if e["reason"] == "Scheduled")
        assert scheduled["eventTime"] is not None
        assert _event_sort_key(scheduled) == scheduled["eventTime"]
        # The nameless event contributed nothing.
        assert all(e["involvedObject"]["name"] for e in result["events"])

    def test_nodeclaim_listing_queries_karpenter_v1(self) -> None:
        custom_objects = _custom(self._nodeclaims())
        _collect(self._core(), custom_objects=custom_objects)
        custom_objects.list_cluster_custom_object.assert_called_once_with(
            group="karpenter.sh", version="v1", plural="nodeclaims"
        )


class TestDegradedLookups:
    """Everything beyond the Job and pod events is best-effort and says so."""

    def _core(self) -> FakeCoreV1:
        return FakeCoreV1(
            job_events=[],
            pods=[_pod("trainer-fghij", "i-0replacement"), _pod("trainer-nonode", None)],
            pod_events=[],
            related={
                ("Node", "i-0replacement"): ApiException(status=403, reason="Forbidden"),
            },
        )

    def test_job_read_failure_is_recorded_and_the_plain_shape_still_matches(self) -> None:
        core = FakeCoreV1(
            job_events=[],
            pods=[],
            pod_events=[
                _event("Pod", "trainer-zzzzz", "Evicted", "Evicted pod: Drifted"),
                _event("Pod", "trainer-3-zzzzz", "Started", "indexed shape"),
            ],
        )
        batch_v1 = MagicMock()
        batch_v1.read_namespaced_job.side_effect = ApiException(status=404, reason="Not Found")
        result = _collect(core, batch_v1=batch_v1)
        assert result["scope"]["errors"] == ["Job gco-jobs/trainer: (404) Not Found"]
        # Without the Job, only the plain "<job>-<suffix>" shape is trusted.
        assert result["scope"]["pods"] == ["trainer-zzzzz"]

    def test_api_exceptions_are_reduced_to_status_and_standard_phrase(self) -> None:
        """Only the HTTP status, with the standard phrase for it, reaches scope.errors.

        An ApiException's str carries the response headers and body, and its
        ``reason`` echoes whatever the server sent; neither may reach the
        caller. The phrase is derived from the status code, not read from
        the exception, so a server-supplied reason is never reflected.
        """
        refused = ApiException(status=403, reason="Forbidden by webhook internal-policy.example")
        refused.body = '{"kind":"Status","message":"nodeclaims.karpenter.sh is forbidden"}'
        core = FakeCoreV1(
            job_events=[],
            pods=[_pod("trainer-a1b2c", "i-0abc")],
            pod_events=[],
            related={("Node", "i-0abc"): refused},
        )
        custom_objects = MagicMock()
        custom_objects.list_cluster_custom_object.side_effect = ApiException(
            status=404, reason="Not Found"
        )
        result = _collect(core, custom_objects=custom_objects)
        assert result["scope"]["errors"] == [
            "NodeClaims: (404) Not Found",
            "Node i-0abc events: (403) Forbidden",
        ]
        assert "internal-policy.example" not in json.dumps(result)

    def test_exception_text_never_reaches_the_response(self) -> None:
        """A non-API failure is reported by class name; its text stays in the log.

        The kubernetes client lets transport errors through as urllib3
        exceptions whose text names the API server host and the request URL,
        and raises ``ApiException(status=0, reason=<raw SSL error>)`` for a
        TLS failure. Both are the information-exposure shape CodeQL flags
        (py/stack-trace-exposure, CWE-209): exception text in an HTTP
        response. The server log keeps the full text for the operator.
        """
        leak = (
            "HTTPSConnectionPool(host='ABCDEF0123456789.gr7.us-east-1.eks.amazonaws.com', port=443)"
        )
        core = FakeCoreV1(
            job_events=[],
            pods=[_pod("trainer-a1b2c", "i-0abc"), _pod("trainer-d3e4f", "i-0def")],
            pod_events=[],
            related={
                ("Node", "i-0abc"): RuntimeError(leak),
                ("Node", "i-0def"): ApiException(status=0, reason=f"SSLError\n{leak}"),
            },
        )
        batch_v1 = MagicMock()
        batch_v1.read_namespaced_job.side_effect = ConnectionError(leak)
        custom_objects = MagicMock()
        custom_objects.list_cluster_custom_object.side_effect = ApiException(
            status=599, reason="Network Connect Timeout Error"
        )
        with patch("gco.services.api_shared.logger") as logger:
            result = _collect(core, batch_v1=batch_v1, custom_objects=custom_objects)
        assert result["scope"]["errors"] == [
            "Job gco-jobs/trainer: ConnectionError",
            "NodeClaims: ApiException (599)",
            "Node i-0abc events: RuntimeError",
            "Node i-0def events: ApiException (0)",
        ]
        assert "eks.amazonaws.com" not in json.dumps(result)
        assert "Network Connect" not in json.dumps(result)
        # The operator still sees the full text, once per failed lookup.
        logged = " ".join(
            str(arg)
            for call in logger.warning.call_args_list + logger.info.call_args_list
            for arg in call.args
        )
        assert logged.count("eks.amazonaws.com") == 3

    def test_nodeclaim_listing_failure_keeps_node_events(self) -> None:
        core = FakeCoreV1(
            job_events=[],
            pods=[_pod("trainer-fghij", "i-0replacement")],
            pod_events=[],
            related={
                ("Node", "i-0replacement"): [
                    _event("Node", "i-0replacement", "InstanceUnhealthy", "unhealthy")
                ]
            },
        )
        custom_objects = MagicMock()
        custom_objects.list_cluster_custom_object.side_effect = ApiException(
            status=404, reason="Not Found"
        )
        result = _collect(core, custom_objects=custom_objects)
        assert [e["reason"] for e in _by_kind(result["events"], "Node")] == ["InstanceUnhealthy"]
        assert result["scope"]["nodeclaims"] == []
        assert result["scope"]["errors"] == ["NodeClaims: (404) Not Found"]

    def test_refused_event_read_is_recorded_per_target_and_others_continue(self) -> None:
        core = FakeCoreV1(
            job_events=[],
            pods=[_pod("trainer-a1b2c", "i-0refused"), _pod("trainer-d3e4f", "i-0readable")],
            pod_events=[],
            related={
                ("Node", "i-0refused"): ApiException(status=403, reason="Forbidden"),
                ("Node", "i-0readable"): [
                    _event(
                        "Node", "i-0readable", "DisruptionTerminating", "Disrupting Node: Drifted"
                    )
                ],
                ("NodeClaim", "gpu-ok"): ApiException(status=403, reason="Forbidden"),
            },
        )
        custom_objects = _custom(
            [{"metadata": {"name": "gpu-ok"}, "status": {"nodeName": "i-0readable"}}]
        )
        result = _collect(core, custom_objects=custom_objects)
        assert [e["reason"] for e in result["events"]] == ["DisruptionTerminating"]
        assert result["scope"]["errors"] == [
            "Node i-0refused events: (403) Forbidden",
            "NodeClaim gpu-ok events: (403) Forbidden",
        ]
        assert result["scope"]["nodes"] == ["i-0readable", "i-0refused"]
        assert result["scope"]["nodeclaims"] == ["gpu-ok"]

    def test_pods_without_a_node_skip_every_node_lookup(self) -> None:
        core = FakeCoreV1(job_events=[], pods=[_pod("trainer-a1b2c", None)], pod_events=[])
        custom_objects = _custom([])
        result = _collect(core, custom_objects=custom_objects)
        custom_objects.list_cluster_custom_object.assert_not_called()
        assert len(core.event_calls) == 2
        assert result["scope"] == {
            "pods": ["trainer-a1b2c"],
            "deleted_pods": [],
            "nodes": [],
            "nodeclaims": [],
            "errors": [],
        }

    def test_pods_with_malformed_metadata_contribute_nothing(self) -> None:
        core = FakeCoreV1(
            job_events=[],
            pods=[SimpleNamespace(metadata=None, spec=None), SimpleNamespace()],
            pod_events=[],
        )
        result = _collect(core)
        assert result["scope"]["pods"] == []
        assert result["scope"]["nodes"] == []

    def test_required_reads_raise(self) -> None:
        """The Job events and pod listing are the endpoint; their failure is the caller's."""
        core = MagicMock()
        core.list_namespaced_event.side_effect = RuntimeError("apiserver down")
        with pytest.raises(RuntimeError, match="apiserver down"):
            _collect(core)


class TestPodNameRecords:
    """Which pods count as the Job's: live, recorded by the Job, or shaped like its pods."""

    def test_deleted_pod_recorded_by_the_job_is_covered_without_any_pod_event(self) -> None:
        core = FakeCoreV1(
            job_events=[
                _event("Job", JOB, "SuccessfulDelete", "Deleted pod: trainer-gone1"),
                _event("Job", JOB, "SuccessfulCreate", "Created pod: trainer-live2"),
                _event("Job", JOB, "Completed", "Job completed"),
            ],
            pods=[_pod("trainer-live2", None)],
            pod_events=[],
        )
        result = _collect(core)
        assert result["scope"]["pods"] == ["trainer-gone1", "trainer-live2"]
        assert result["scope"]["deleted_pods"] == ["trainer-gone1"]

    def test_indexed_job_admits_the_index_shape(self) -> None:
        core = FakeCoreV1(
            job_events=[],
            pods=[],
            pod_events=[
                _event("Pod", "trainer-0-a1b2c", "Started", ""),
                _event("Pod", "trainer-12-d3e4f", "Started", ""),
                _event("Pod", "trainer-g5h6j", "Started", ""),
                _event("Pod", "trainer", "Started", "the Job's own name is not a pod"),
                _event("Pod", "trainer-a1b2c-extra", "Started", "too long"),
                _event("Pod", "retrainer-a1b2c", "Started", "different job"),
            ],
        )
        result = _collect(core, batch_v1=_batch("Indexed"))
        assert result["scope"]["pods"] == ["trainer-0-a1b2c", "trainer-12-d3e4f", "trainer-g5h6j"]

    def test_a_pod_name_with_a_trailing_newline_is_not_the_jobs(self) -> None:
        # The name check is a fullmatch: ``$`` alone also matches before a final newline.
        core = FakeCoreV1(
            job_events=[],
            pods=[],
            pod_events=[
                _event("Pod", "trainer-a1b2c", "Started", ""),
                _event("Pod", "trainer-d3e4f\n", "Started", ""),
            ],
        )
        result = _collect(core)
        assert result["scope"]["pods"] == ["trainer-a1b2c"]

    def test_scheduled_record_that_does_not_parse_adds_no_node(self) -> None:
        core = FakeCoreV1(
            job_events=[],
            pods=[],
            pod_events=[
                _event("Pod", "trainer-a1b2c", "Scheduled", "unexpected wording"),
                _event("Pod", "trainer-a1b2c", "Nominated", "Pod should schedule on: "),
            ],
        )
        result = _collect(core)
        assert result["scope"]["nodes"] == []
        assert result["scope"]["nodeclaims"] == []


class _Event(SimpleNamespace):
    """An event a test can hold a weak reference to, which a plain ``SimpleNamespace`` is not."""


class PodEventsOnRequest(FakeCoreV1):
    """Builds each page of the namespace's pod events only when it is asked for.

    As each page is asked for, ``held`` records how many of the events served
    on the pages before the previous one are still in memory, as (other Jobs'
    events, this Job's events). The reader may still hold the previous page
    while it asks for the next, but nothing older than that.
    """

    def __init__(self, names: list[str]) -> None:
        super().__init__(job_events=[], pods=[], pod_events=[])
        self.names = names
        self.served: list[list[tuple[bool, weakref.ref[_Event]]]] = []
        self.held: list[tuple[int, int]] = []

    def list_namespaced_event(
        self,
        namespace: str,
        field_selector: str,
        *,
        limit: int | None = None,
        _continue: str | None = None,
    ) -> SimpleNamespace:
        if field_selector != "involvedObject.kind=Pod":
            return super().list_namespaced_event(namespace, field_selector)
        assert limit is not None
        self.pod_event_pages.append((limit, _continue))
        gc.collect()
        alive = [ours for page in self.served[:-1] for ours, ref in page if ref() is not None]
        self.held.append((alive.count(False), alive.count(True)))
        start = int(_continue) if _continue else 0
        end = min(start + limit, len(self.names))
        items = [
            _Event(**vars(_event("Pod", name, "Started", ""))) for name in self.names[start:end]
        ]
        self.served.append(
            [(e.involved_object.name.startswith(f"{JOB}-"), weakref.ref(e)) for e in items]
        )
        following = str(end) if end < len(self.names) else None
        return SimpleNamespace(items=items, metadata=SimpleNamespace(_continue=following))


class TestPagedPodEvents:
    """The namespace's pod events are read 500 a page and reduced to the Job's page by page.

    Pod events do not name their pod's Job, so the read lists every pod event
    in the namespace, which in a busy one is tens of thousands within the
    event TTL. Only the events about the Job's pods are kept.
    """

    _JOB_EVENT_AT = {
        # Page 1 (events 0-499)
        10: ("trainer-fghij", "Scheduled", "Successfully assigned gco-jobs/trainer-fghij to i-0a"),
        30: ("trainer-0-a1b2c", "Started", "an Indexed pod"),
        # Page 2 (events 500-999)
        600: ("trainer-abcde", "Evicted", "Evicted pod: Forceful Termination"),
        # Page 3 (events 1000-1233)
        1100: ("trainer-12-d3e4f", "Started", "an Indexed pod"),
        1150: ("trainer-recorded", "Started", "named only by the Job's own record"),
        1200: ("trainer-fghij", "Started", "the live pod again"),
    }
    _OTHER_AT = {
        # Near misses, one or two a page; every other event is another Job's.
        20: "retrainer-a1b2c",
        700: "trainer-a1b2c-extra",
        800: "trainer",
        1210: "trainer-d3e4f\n",
    }

    def _core(self, **overrides: Any) -> FakeCoreV1:
        pod_events: list[Any] = []
        for index in range(1234):
            if index in self._JOB_EVENT_AT:
                name, reason, message = self._JOB_EVENT_AT[index]
                pod_events.append(_event("Pod", name, reason, message, host="i-0a"))
            else:
                name = self._OTHER_AT.get(index, f"other-{index:05d}")
                pod_events.append(_event("Pod", name, "Started", "", host="i-0other"))
        pod_events[900] = SimpleNamespace(**{**vars(pod_events[900]), "involved_object": None})
        kwargs: dict[str, Any] = {
            "job_events": [
                _event("Job", JOB, "SuccessfulCreate", "Created pod: trainer-abcde"),
                _event("Job", JOB, "SuccessfulCreate", "Created pod: trainer-recorded"),
            ],
            "pods": [_pod("trainer-fghij", "i-0a")],
            "pod_events": pod_events,
        }
        kwargs.update(overrides)
        return FakeCoreV1(**kwargs)

    def test_the_jobs_events_are_kept_from_every_page_and_the_rest_dropped(self) -> None:
        core = self._core()

        result = _collect(core, batch_v1=_batch("Indexed"))

        assert core.pod_event_pages == [(500, None), (500, "500"), (500, "1000")]
        pod_events = _by_kind(result["events"], "Pod")
        assert sorted(e["message"] for e in pod_events) == sorted(
            message for _name, _reason, message in self._JOB_EVENT_AT.values()
        )
        assert result["scope"]["pods"] == [
            "trainer-0-a1b2c",
            "trainer-12-d3e4f",
            "trainer-abcde",
            "trainer-fghij",
            "trainer-recorded",
        ]
        # The other Jobs' pods ran on i-0other, which stays out.
        assert result["scope"]["nodes"] == ["i-0a"]
        # The same answer one unpaged list gives.
        assert result == _collect(self._core(paginate=False), batch_v1=_batch("Indexed"))

    def test_another_jobs_events_do_not_outlive_their_page(self) -> None:
        """What the read holds is bounded by the events it returns, not the namespace's."""
        mine = {3, 777, 1234, 1550}
        names = [f"{JOB}-{i:05d}" if i in mine else f"other-{i:05d}" for i in range(1600)]
        core = PodEventsOnRequest(names)

        result = _collect(core)

        assert [token for _limit, token in core.pod_event_pages] == [None, "500", "1000", "1500"]
        # When the third and fourth pages were asked for, the other Jobs' events
        # of the first (and second) page were gone, and this Job's were kept.
        assert core.held == [(0, 0), (0, 0), (0, 1), (0, 2)]
        assert result["scope"]["pods"] == [f"{JOB}-{i:05d}" for i in sorted(mine)]

    def test_a_page_that_fails_fails_the_read(self) -> None:
        core = self._core(page_error=ApiException(status=410, reason="Gone"))

        with pytest.raises(ApiException) as error:
            _collect(core)

        assert error.value.status == 410
        assert core.pod_event_pages == [(500, None), (500, "500")]


class TestNamePattern:
    def test_plain_and_indexed_shapes(self) -> None:
        plain = _job_pod_name_pattern("trainer", indexed=False)
        assert plain.match("trainer-a1b2c")
        assert not plain.match("trainer-0-a1b2c")
        assert not plain.match("trainer-A1B2C")
        indexed = _job_pod_name_pattern("trainer", indexed=True)
        assert indexed.match("trainer-a1b2c")
        assert indexed.match("trainer-0-a1b2c")
        assert not indexed.match("trainer-0-a1b2c-x")

    def test_regex_metacharacters_in_the_job_name_are_literal(self) -> None:
        pattern = _job_pod_name_pattern("a.b", indexed=False)
        assert pattern.match("a.b-a1b2c")
        assert not pattern.match("axb-a1b2c")

    def test_long_job_names_are_truncated_the_way_kubernetes_truncates_them(self) -> None:
        """A 60-character Job gets pods named from its first 58 characters."""
        job_name = "j" * 60
        pattern = _job_pod_name_pattern(job_name, indexed=False)
        assert pattern.match("j" * 58 + "a1b2c")
        assert not pattern.match(job_name + "-a1b2c")


class TestNodeClaimsForNodes:
    def test_non_dict_listing_matches_nothing(self) -> None:
        assert _nodeclaims_for_nodes(_custom(MagicMock()), {"i-0abc"}) == set()
        assert _nodeclaims_for_nodes(_custom({"items": "not-a-list"}), {"i-0abc"}) == set()

    def test_matches_by_status_node_name(self) -> None:
        custom_objects = _custom(
            [
                {"metadata": {"name": "gpu-1"}, "status": {"nodeName": "i-0abc"}},
                {"metadata": {"name": "gpu-2"}, "status": {"nodeName": "i-0def"}},
                {"metadata": {"name": ""}, "status": {"nodeName": "i-0abc"}},
            ]
        )
        assert _nodeclaims_for_nodes(custom_objects, {"i-0abc"}) == {"gpu-1"}


@pytest.mark.asyncio
async def test_route_returns_the_collected_events_and_scope() -> None:
    import gco.services.api_routes.jobs as routes

    processor = MagicMock()
    processor.cluster_id = "cluster"
    processor.region = "us-east-1"
    collected = {
        "events": [{"reason": "SpotInterrupted", "involvedObject": {"kind": "Node"}}],
        "scope": {"pods": [], "deleted_pods": [], "nodes": ["i-0"], "nodeclaims": [], "errors": []},
    }
    with (
        patch.object(routes, "_check_processor", return_value=processor),
        patch.object(routes, "_check_namespace"),
        patch.object(routes, "_collect_job_events", return_value=collected) as collect,
    ):
        response = await routes.get_job_events("gco-jobs", "trainer")
    collect.assert_called_once_with(
        processor.core_v1,
        processor.batch_v1,
        processor.custom_objects,
        namespace="gco-jobs",
        job_name="trainer",
    )
    body = json.loads(response.body)
    assert body["count"] == 1
    assert body["events"] == collected["events"]
    assert body["scope"] == collected["scope"]

    with (
        patch.object(routes, "_check_processor", return_value=processor),
        patch.object(routes, "_check_namespace"),
        patch.object(routes, "_collect_job_events", side_effect=RuntimeError("boom")),
        pytest.raises(HTTPException) as error,
    ):
        await routes.get_job_events("gco-jobs", "trainer")
    assert error.value.status_code == 500
