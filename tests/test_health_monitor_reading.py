"""One complete cluster reading per health refresh
(`gco/services/health_monitor.py`), driven with `V1Node` / `V1Pod` objects
built from wire JSON: a refresh reads metrics-server once and lists nodes and
pods once each, 500 objects a page with every page counted (a Job whose pods
span pages counts once), the pod list asking only for pods that have not
finished (`status.phase!=Succeeded,status.phase!=Failed`), each page reduced to
running totals and freed before the next page is read (weak references show no
earlier page's node or pod alive when a page is asked for), the page-by-page
figures identical to those computed from the whole lists at once (a Hypothesis
property over generated clusters with mixed phases, namespaces, owners,
requests and quantities, refused ones included, and 2,345 typed pods over five
pages), concurrent callers share one refresh (and a cancelled caller does not
cancel it), a failed read is never healthy, nor is a failed page counted as
part of a list, nor a node or pod that cannot be counted — the last complete
reading stands in for up to 60 seconds with a message naming the failed read
and its age, then the status is unhealthy naming the read — utilization above
100% (over-commit) is judged against the thresholds instead of failing
validation, and `active_jobs` counts distinct Jobs with a pending or running
pod in the job namespaces (`ALLOWED_NAMESPACES`).

Drives ``HealthMonitor.get_health_status`` with typed node and pod objects
(``V1Node.from_dict`` / ``V1Pod.from_dict`` from wire JSON) behind mocked API
clients. Pins that a refresh reads metrics-server once and lists nodes and pods
once each, a page at a time, keeping only totals between pages, that those
totals give exactly the figures the whole lists give, that concurrent callers
share one refresh, that a failed read is never reported as healthy (the last
complete reading stands in for up to 60 seconds, after which the status is
unhealthy and names the failed read), that utilization above 100% (over-commit)
is a legal reading judged against the thresholds instead of a validation error,
that a reading carries its allocatable and requested GPU counts (no GPU nodes
and idle GPUs both read 0%), and that ``active_jobs`` counts Jobs, not pods, in
the job namespaces.
"""

from __future__ import annotations

import asyncio
import gc
import random
import time
import weakref
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from kubernetes import config as k8s_config
from kubernetes.client.exceptions import ApiException
from kubernetes.client.models import V1ListMeta, V1Node, V1NodeList, V1Pod, V1PodList

from gco.job_admission import parse_cpu_millicores, parse_gpu_count, parse_memory_bytes
from gco.k8s_objects import ObjectShapeError, present
from gco.k8s_quantity import parse_quantity
from gco.models import RequestedResources, ResourceThresholds, ResourceUtilization
from gco.services import health_monitor as hm


class FakeClock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


def _node(name: str, cpu: str = "4", memory: str = "16Gi", gpus: int | None = None) -> V1Node:
    allocatable = {"cpu": cpu, "memory": memory}
    if gpus is not None:
        allocatable["nvidia.com/gpu"] = str(gpus)
    return V1Node.from_dict({"metadata": {"name": name}, "status": {"allocatable": allocatable}})


def _pod(
    name: str,
    namespace: str,
    phase: str,
    *,
    job: str | None = None,
    gpus: int | None = None,
) -> V1Pod:
    requests = {"cpu": "1", "memory": "1Gi"}
    if gpus is not None:
        requests["nvidia.com/gpu"] = str(gpus)
    metadata: dict[str, Any] = {"name": name, "namespace": namespace}
    if job is not None:
        metadata["ownerReferences"] = [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "name": job,
                "uid": f"uid-{job}",
                "controller": True,
            }
        ]
    return V1Pod.from_dict(
        {
            "metadata": metadata,
            "spec": {
                "containers": [
                    {"name": "main", "image": "busybox", "resources": {"requests": requests}}
                ]
            },
            "status": {"phase": phase},
        }
    )


def _monitor(
    thresholds: ResourceThresholds | None = None,
    clock: FakeClock | None = None,
    job_namespaces: tuple[str, ...] | None = ("gco-jobs",),
) -> hm.HealthMonitor:
    with patch.object(hm, "config") as cfg, patch.object(hm, "client"):
        cfg.ConfigException = k8s_config.ConfigException
        cfg.load_incluster_config.return_value = None
        return hm.HealthMonitor(
            "c1",
            "us-east-1",
            thresholds
            or ResourceThresholds(cpu_threshold=80, memory_threshold=80, gpu_threshold=60),
            job_namespaces=job_namespaces,
            clock=clock or FakeClock(),
        )


def _serve(
    monitor: hm.HealthMonitor,
    *,
    cpu_usage: str = "1",
    memory_usage: str = "4Gi",
    nodes: list[V1Node] | None = None,
    pods: list[V1Pod] | None = None,
) -> None:
    monitor.metrics_v1beta1.list_cluster_custom_object.return_value = {
        "items": [{"usage": {"cpu": cpu_usage, "memory": memory_usage}}]
    }
    monitor.core_v1.list_node.return_value = SimpleNamespace(
        items=nodes if nodes is not None else [_node("n1")]
    )
    monitor.core_v1.list_pod_for_all_namespaces.return_value = SimpleNamespace(items=pods or [])


UNFINISHED = "status.phase!=Succeeded,status.phase!=Failed"


def _paged(
    pages: list[list[Any] | Exception],
    kind: type[V1NodeList] | type[V1PodList],
    calls: list[dict[str, Any]],
) -> Callable[..., V1NodeList | V1PodList]:
    """A typed list call that answers ``pages`` in order, the way the API server pages a list.

    Each page but the last carries a continue token naming the next one; an
    exception in ``pages`` is raised when its page is asked for. ``calls``
    records the arguments of every call.
    """

    def list_call(**kwargs: Any) -> V1NodeList | V1PodList:
        calls.append(kwargs)
        index = int(kwargs.get("_continue", "0"))
        page = pages[index]
        if isinstance(page, Exception):
            raise page
        metadata = {"continue": str(index + 1)} if index + 1 < len(pages) else {}
        return kind(items=page, metadata=V1ListMeta.from_dict(metadata))

    return list_call


class TestOneReadingPerRefresh:
    @pytest.mark.asyncio
    async def test_a_refresh_lists_nodes_and_pods_once(self):
        monitor = _monitor()
        _serve(monitor, pods=[_pod("p", "gco-jobs", "Running", job="a")])

        status = await monitor.get_health_status()

        assert status.status == "healthy"
        assert monitor.metrics_v1beta1.list_cluster_custom_object.call_count == 1
        assert monitor.core_v1.list_node.call_count == 1
        assert monitor.core_v1.list_pod_for_all_namespaces.call_count == 1

    @pytest.mark.asyncio
    async def test_concurrent_callers_share_one_refresh(self):
        monitor = _monitor()
        _serve(monitor)
        listing = monitor.core_v1.list_pod_for_all_namespaces.return_value

        def slow_pod_list(**_kwargs: Any) -> Any:
            time.sleep(0.2)
            return listing

        monitor.core_v1.list_pod_for_all_namespaces.side_effect = slow_pod_list

        first, second, third = await asyncio.gather(
            monitor.get_health_status(),
            monitor.get_health_status(),
            monitor.get_health_status(),
        )

        assert first is second is third
        assert monitor.core_v1.list_node.call_count == 1
        assert monitor.core_v1.list_pod_for_all_namespaces.call_count == 1

    @pytest.mark.asyncio
    async def test_a_cancelled_caller_does_not_cancel_the_shared_refresh(self):
        monitor = _monitor()
        _serve(monitor)
        listing = monitor.core_v1.list_pod_for_all_namespaces.return_value
        monitor.core_v1.list_pod_for_all_namespaces.side_effect = lambda **_kw: (
            time.sleep(0.2),
            listing,
        )[1]

        impatient = asyncio.create_task(monitor.get_health_status())
        await asyncio.sleep(0.05)
        impatient.cancel()
        status = await monitor.get_health_status()

        assert status.status == "healthy"
        assert monitor.core_v1.list_pod_for_all_namespaces.call_count == 1

    @pytest.mark.asyncio
    async def test_the_next_refresh_reads_again(self):
        monitor = _monitor()
        _serve(monitor)

        await monitor.get_health_status()
        await monitor.get_health_status()

        assert monitor.core_v1.list_node.call_count == 2
        assert not hasattr(hm.HealthMonitor, "_get_active_jobs_count")


class TestPagedLists:
    """Both lists are read 500 objects a page; the pod list asks only for unfinished pods.

    Kubernetes keeps finished pods until something deletes them (its garbage
    collector starts past 12,500 by default), no figure counts them, and the
    health monitor runs in 512 MiB.
    """

    @pytest.mark.asyncio
    async def test_every_page_of_both_lists_is_counted(self):
        monitor = _monitor()
        _serve(monitor)
        node_calls: list[dict[str, Any]] = []
        pod_calls: list[dict[str, Any]] = []
        monitor.core_v1.list_node.side_effect = _paged(
            [[_node("g1", gpus=4)], [_node("g2", gpus=4)]], V1NodeList, node_calls
        )
        monitor.core_v1.list_pod_for_all_namespaces.side_effect = _paged(
            [
                [
                    _pod("a-0", "gco-jobs", "Running", job="a", gpus=2),
                    _pod("wait", "gco-jobs", "Pending"),
                ],
                [_pod("a-1", "gco-jobs", "Running", job="a", gpus=2)],  # Job a again
                [_pod("b-0", "gco-jobs", "Pending", job="b", gpus=1)],
            ],
            V1PodList,
            pod_calls,
        )

        status = await monitor.get_health_status()

        utilization = status.resource_utilization
        assert (utilization.gpu_allocatable, utilization.gpu_requested) == (8, 4)
        assert utilization.gpu == 50.0
        assert status.active_jobs == 2  # a's pods span two pages; a counts once
        assert status.pending_pods == 2
        assert status.pending_requested.gpus == 1
        timeout = monitor._k8s_timeout
        assert node_calls == [
            {"limit": 500, "_request_timeout": timeout},
            {"limit": 500, "_request_timeout": timeout, "_continue": "1"},
        ]
        assert pod_calls == [
            {"limit": 500, "_request_timeout": timeout, "field_selector": UNFINISHED},
            {
                "limit": 500,
                "_request_timeout": timeout,
                "field_selector": UNFINISHED,
                "_continue": "1",
            },
            {
                "limit": 500,
                "_request_timeout": timeout,
                "field_selector": UNFINISHED,
                "_continue": "2",
            },
        ]

    @pytest.mark.asyncio
    async def test_the_pod_list_asks_only_for_pods_that_have_not_finished(self):
        monitor = _monitor()
        _serve(monitor, pods=[_pod("p", "gco-jobs", "Running", job="a")])

        await monitor.get_health_status()

        (pod_call,) = monitor.core_v1.list_pod_for_all_namespaces.call_args_list
        assert pod_call.kwargs["field_selector"] == UNFINISHED
        assert hm.UNFINISHED_PODS_FIELD_SELECTOR == UNFINISHED
        # Every node counts toward allocatable, so the node list selects none.
        (node_call,) = monitor.core_v1.list_node.call_args_list
        assert "field_selector" not in node_call.kwargs

    @pytest.mark.asyncio
    async def test_a_failed_pod_page_is_a_failed_read_not_a_shorter_list(self):
        clock = FakeClock()
        monitor = _monitor(clock=clock)
        _serve(
            monitor,
            pods=[_pod("w-0", "gco-jobs", "Pending"), _pod("w-1", "gco-jobs", "Pending")],
        )
        assert (await monitor.get_health_status()).pending_pods == 2
        calls: list[dict[str, Any]] = []
        monitor.core_v1.list_pod_for_all_namespaces.side_effect = _paged(
            [[_pod("w-0", "gco-jobs", "Pending")], ApiException(status=410, reason="Gone")],
            V1PodList,
            calls,
        )
        clock.now += 10

        stale = await monitor.get_health_status()

        assert [call.get("_continue") for call in calls] == [None, "1"]
        # The last complete reading, not the first page's one pending pod.
        assert stale.pending_pods == 2
        assert stale.message == "Using the reading from 10s ago (listing pods failed)"

        clock.now += hm.LAST_GOOD_READING_MAX_AGE_SECONDS
        expired = await monitor.get_health_status()

        assert expired.status == "unhealthy"
        assert expired.message == "Health check error: listing pods failed"
        assert (expired.resource_utilization, expired.pending_pods) == (None, None)

    @pytest.mark.asyncio
    async def test_a_failed_node_page_is_a_failed_read(self):
        monitor = _monitor()
        _serve(monitor)
        calls: list[dict[str, Any]] = []
        monitor.core_v1.list_node.side_effect = _paged(
            [[_node("g1", gpus=4)], TimeoutError("read timed out")], V1NodeList, calls
        )

        status = await monitor.get_health_status()

        assert len(calls) == 2
        assert status.status == "unhealthy"
        assert status.message == "Health check error: listing nodes failed"
        assert status.resource_utilization is None
        monitor.core_v1.list_pod_for_all_namespaces.assert_not_called()


#: The status of a reading whose node, pod or node-metrics item cannot be counted.
RESOURCES_FAILED = "reading node and pod resources failed"

_SYSTEM_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease"})


def _figures_from_whole_lists(
    node_metrics: dict[str, Any], nodes: list[Any], pods: list[Any], job_namespaces: frozenset[str]
) -> hm.ClusterReading:
    """The figures of one reading, computed from the whole node and pod lists at once.

    The computation the health monitor made before it reduced each page to
    totals, line for line: the reference that the page-by-page reading must
    match exactly, on every input this accepts and by failing on every input
    it refuses.
    """
    gpu_allocatable = 0
    for node in nodes:
        allocatable = present(node.status, "node.status").allocatable or {}
        gpu_allocatable += parse_gpu_count(allocatable.get("nvidia.com/gpu"))
    gpu_requested = 0
    for pod in pods:
        if present(pod.status, "pod.status").phase == "Running":
            for container in present(pod.spec, "pod.spec").containers:
                if container.resources and container.resources.requests:
                    gpu_requested += parse_gpu_count(
                        container.resources.requests.get("nvidia.com/gpu")
                    )

    cpu_capacity = 0.0
    for node in nodes:
        allocatable = present(node.status, "node.status").allocatable or {}
        cpu_capacity += parse_cpu_millicores(allocatable.get("cpu"))
    cpu_usage = 0.0
    for item in node_metrics.get("items", []):
        cpu_usage += float(parse_quantity(item["usage"]["cpu"]) * 1000)
    cpu = (cpu_usage / cpu_capacity) * 100 if cpu_capacity > 0 else 0.0

    memory_capacity = 0
    for node in nodes:
        allocatable = present(node.status, "node.status").allocatable or {}
        memory_capacity += parse_memory_bytes(allocatable.get("memory", "0"))
    memory_usage = 0
    for item in node_metrics.get("items", []):
        memory_usage += parse_memory_bytes(item["usage"]["memory"])
    memory = (memory_usage / memory_capacity) * 100 if memory_capacity > 0 else 0.0

    utilization = ResourceUtilization(
        cpu=cpu,
        memory=memory,
        gpu=(gpu_requested / gpu_allocatable) * 100 if gpu_allocatable > 0 else 0.0,
        gpu_allocatable=gpu_allocatable,
        gpu_requested=gpu_requested,
    )

    active_job_uids: set[str] = set()
    pending_pods = 0
    for pod in pods:
        metadata = present(pod.metadata, "pod.metadata")
        if metadata.namespace in _SYSTEM_NAMESPACES:
            continue
        phase = present(pod.status, "pod.status").phase
        if phase == "Pending":
            pending_pods += 1
        if phase in ("Pending", "Running") and metadata.namespace in job_namespaces:
            for owner in metadata.owner_references or []:
                if owner.kind == "Job":
                    active_job_uids.add(owner.uid)

    pending_cpu_millicores = 0.0
    pending_memory_bytes = 0
    pending_gpus = 0
    for pod in pods:
        if present(pod.metadata, "pod.metadata").namespace in _SYSTEM_NAMESPACES:
            continue
        if present(pod.status, "pod.status").phase != "Pending":
            continue
        for container in present(pod.spec, "pod.spec").containers:
            if container.resources and container.resources.requests:
                requests = container.resources.requests
                pending_cpu_millicores += parse_cpu_millicores(requests.get("cpu"))
                pending_memory_bytes += parse_memory_bytes(requests.get("memory", "0"))
                pending_gpus += parse_gpu_count(requests.get("nvidia.com/gpu"))
    pending_requested = RequestedResources(
        cpu_vcpus=pending_cpu_millicores / 1000,
        memory_gb=pending_memory_bytes / (1024 * 1024 * 1024),
        gpus=pending_gpus,
    )
    return utilization, len(active_job_uids), pending_pods, pending_requested


def _outcome(compute: Callable[[], Any]) -> Any:
    """What ``compute`` returns, or the exception it raises."""
    try:
        return compute()
    except Exception as exc:
        return exc


def _served(pages: list[list[Any]]) -> Callable[..., SimpleNamespace]:
    """A list call that answers ``pages`` of duck-typed objects in order, with continue tokens."""

    def list_call(**kwargs: Any) -> SimpleNamespace:
        index = int(kwargs.get("_continue", "0"))
        following = str(index + 1) if index + 1 < len(pages) else None
        return SimpleNamespace(items=pages[index], metadata=SimpleNamespace(_continue=following))

    return list_call


def _sliced(
    items: list[Any], kind: type[V1NodeList] | type[V1PodList], calls: list[dict[str, Any]]
) -> Callable[..., V1NodeList | V1PodList]:
    """A typed list call that pages ``items`` by the ``limit`` asked for, as the API server does."""

    def list_call(**kwargs: Any) -> V1NodeList | V1PodList:
        calls.append(kwargs)
        start = int(kwargs.get("_continue", "0"))
        end = min(start + kwargs["limit"], len(items))
        metadata = {"continue": str(end)} if end < len(items) else {}
        return kind(items=items[start:end], metadata=V1ListMeta.from_dict(metadata))

    return list_call


_ZERO_QUANTITIES: tuple[object, ...] = (None, "", "  ")
_REFUSED_QUANTITIES: dict[str, tuple[object, ...]] = {
    "cpu": ("lots", "-1", "1x1"),
    "memory": ("lots", "-1Gi", "1x1"),
    "nvidia.com/gpu": ("lots", "-1", "0.5"),
}
_REQUESTS: dict[str, tuple[object, ...]] = {
    "cpu": ("1", "2", "250m", "500m", "1500m", "0.5", "1000000000n", "2500000u", 1, 2, 0.5),
    "memory": ("1Gi", "512Mi", "1.5Gi", "1G", "1000k", "128Ki", "1048576", 1073741824),
    "nvidia.com/gpu": ("0", "1", "2", "4", "8", 1, 2),
}
_ALLOCATABLE: dict[str, tuple[object, ...]] = {
    "cpu": ("4", "8", "3920m", "95690m", 4),
    "memory": ("16Gi", "15944904Ki", "64Gi", "1T"),
    "nvidia.com/gpu": ("0", "1", "4", "8"),
}


@st.composite
def _clusters(draw: st.DrawFn) -> SimpleNamespace:
    """Node metrics, pages of nodes and pods, and the job namespaces of a generated cluster.

    Pods come in every phase (finished ones too, as a list that ignored the
    field selector would return them) and namespace, owned by Jobs that span
    pages or by other controllers or by nothing; quantities in each form the
    parsers accept, or read as zero, or (in some examples) refuse; containers
    without resources or requests; pods without a spec, and now and then an
    object without its status or metadata or a metrics item without usage.
    """
    # Percent of the quantities and objects that are refused or broken: none
    # in half the examples, so that most are readings, a few, some or many
    # in the others.
    broken = draw(st.sampled_from((0, 0, 0, 1, 5, 25)))

    def chance(percent: int) -> bool:
        return percent > 0 and draw(st.integers(0, 99)) < percent

    def quantity(key: str, accepted: tuple[object, ...]) -> object:
        if chance(broken):
            return draw(st.sampled_from(_REFUSED_QUANTITIES[key]))
        return draw(st.sampled_from(accepted + _ZERO_QUANTITIES))

    def container() -> SimpleNamespace:
        shape = draw(st.sampled_from(("requests", "requests", "none", "no-requests", "empty")))
        if shape == "none":
            return SimpleNamespace(resources=None)
        if shape == "no-requests":
            return SimpleNamespace(resources=SimpleNamespace(requests=None))
        if shape == "empty":
            return SimpleNamespace(resources=SimpleNamespace(requests={}))
        requests = {
            key: quantity(key, accepted) for key, accepted in _REQUESTS.items() if not chance(30)
        }
        return SimpleNamespace(resources=SimpleNamespace(requests=requests))

    def pod() -> SimpleNamespace:
        owners = draw(
            st.none()
            | st.lists(
                st.builds(
                    SimpleNamespace,
                    kind=st.sampled_from(("Job", "Job", "ReplicaSet")),
                    uid=st.sampled_from(("uid-a", "uid-b", "uid-c", "uid-d", "uid-e")),
                ),
                max_size=2,
            )
        )
        namespace = draw(
            st.sampled_from(("gco-jobs", "team-a", "default", "monitoring", *_SYSTEM_NAMESPACES))
        )
        phase = draw(
            st.sampled_from(("Pending", "Running", "Unknown", "Succeeded", "Failed", None))
        )
        containers = [container() for _ in range(draw(st.integers(0, 3)))]
        return SimpleNamespace(
            metadata=None
            if chance(broken)
            else SimpleNamespace(namespace=namespace, owner_references=owners),
            spec=None if chance(10) else SimpleNamespace(containers=containers),
            status=None if chance(broken) else SimpleNamespace(phase=phase),
        )

    def node() -> SimpleNamespace:
        shape = draw(
            st.sampled_from(("allocatable", "allocatable", "allocatable", "none", "empty"))
        )
        allocatable: dict[str, object] | None = {} if shape == "empty" else None
        if shape == "allocatable":
            allocatable = {
                key: quantity(key, accepted)
                for key, accepted in _ALLOCATABLE.items()
                if not chance(20)
            }
        status = None if chance(broken) else SimpleNamespace(allocatable=allocatable)
        return SimpleNamespace(status=status)

    def usage() -> dict[str, Any]:
        if chance(broken):
            return draw(
                st.sampled_from(
                    (
                        {},
                        {"usage": {"cpu": "lots", "memory": "1Gi"}},
                        {"usage": {"cpu": "-1", "memory": "1Gi"}},
                        {"usage": {"cpu": "1", "memory": "-1Gi"}},
                    )
                )
            )
        cpu = draw(st.sampled_from(("1500m", "2507348u", "1000000000n", "3", "250m", "0")))
        memory = draw(st.sampled_from(("4Gi", "123456Ki", "1000M", "0")))
        return {"usage": {"cpu": cpu, "memory": memory}}

    return SimpleNamespace(
        node_metrics={"items": [usage() for _ in range(draw(st.integers(0, 4)))]},
        node_pages=[
            [node() for _ in range(draw(st.integers(0, 3)))] for _ in range(draw(st.integers(1, 3)))
        ],
        pod_pages=[
            [pod() for _ in range(draw(st.integers(0, 6)))] for _ in range(draw(st.integers(1, 4)))
        ],
        job_namespaces=frozenset(
            draw(st.sets(st.sampled_from(("gco-jobs", "team-a", "default", "kube-system"))))
        ),
    )


def _typed_node(rng: random.Random, index: int) -> V1Node:
    allocatable = {
        "cpu": rng.choice(("3920m", "7910m", "15890m", "95690m")),
        "memory": rng.choice(("15944904Ki", "31758520Ki", "63527872Ki")),
        "pods": "110",
    }
    if rng.random() < 0.25:
        allocatable["nvidia.com/gpu"] = rng.choice(("1", "4", "8"))
    return V1Node.from_dict(
        {"metadata": {"name": f"node-{index}"}, "status": {"allocatable": allocatable}}
    )


def _typed_pod(rng: random.Random, index: int) -> V1Pod:
    requests: dict[str, str] = {}
    if rng.random() < 0.9:
        requests["cpu"] = rng.choice(("100m", "250m", "1", "2", "1500m", "0.5"))
    if rng.random() < 0.9:
        requests["memory"] = rng.choice(("128Mi", "1Gi", "1.5Gi", "4G", "1000k"))
    if rng.random() < 0.3:
        requests["nvidia.com/gpu"] = rng.choice(("1", "2", "4", "8"))
    metadata: dict[str, Any] = {
        "name": f"pod-{index}",
        "namespace": rng.choice(("gco-jobs", "gco-jobs", "team-a", "default", "kube-system")),
    }
    if rng.random() < 0.8:
        job = f"job-{rng.randrange(400)}"
        metadata["ownerReferences"] = [
            {"apiVersion": "batch/v1", "kind": "Job", "name": job, "uid": f"uid-{job}"}
        ]
    containers = [
        {"name": f"c{number}", "image": "busybox", "resources": {"requests": requests}}
        for number in range(rng.randint(1, 2))
    ]
    return V1Pod.from_dict(
        {
            "metadata": metadata,
            "spec": {"containers": containers},
            "status": {"phase": rng.choice(("Pending", "Running", "Running", "Unknown"))},
        }
    )


class TestPageByPageFiguresMatchTheWholeLists:
    """Totals kept page by page give exactly the figures the whole lists gave at once.

    The same parsing helpers, namespace rules and rounding: every figure is
    equal and prints the same (``repr``), and an input the whole-list
    computation refused fails the reading as ``reading node and pod
    resources``.
    """

    @settings(
        max_examples=200,
        # Each example runs a reading on its own event loop.
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(cluster=_clusters())
    def test_the_same_figures_or_the_same_failure(self, cluster: SimpleNamespace) -> None:
        nodes = [node for page in cluster.node_pages for node in page]
        pods = [pod for page in cluster.pod_pages for pod in page]
        whole = _outcome(
            lambda: _figures_from_whole_lists(
                cluster.node_metrics, nodes, pods, cluster.job_namespaces
            )
        )
        monitor = _monitor(job_namespaces=tuple(cluster.job_namespaces))
        monitor.metrics_v1beta1.list_cluster_custom_object.return_value = cluster.node_metrics
        monitor.core_v1.list_node.side_effect = _served(cluster.node_pages)
        monitor.core_v1.list_pod_for_all_namespaces.side_effect = _served(cluster.pod_pages)

        paged = _outcome(lambda: asyncio.run(monitor.get_cluster_metrics()))

        if isinstance(whole, Exception):
            assert isinstance(paged, hm.ClusterReadError), paged
            assert str(paged) == RESOURCES_FAILED
        else:
            assert paged == whole
            assert repr(paged) == repr(whole)

    @pytest.mark.asyncio
    async def test_thousands_of_typed_pods_over_five_pages(self) -> None:
        rng = random.Random(20261204)
        nodes = [_typed_node(rng, index) for index in range(1234)]
        pods = [_typed_pod(rng, index) for index in range(2345)]
        node_metrics = {
            "items": [
                {
                    "usage": {
                        "cpu": f"{rng.randrange(96_000_000)}u",
                        "memory": f"{rng.randrange(64 * 1024 * 1024)}Ki",
                    }
                }
                for _ in nodes
            ]
        }
        job_namespaces = ("gco-jobs", "team-a")
        monitor = _monitor(job_namespaces=job_namespaces)
        monitor.metrics_v1beta1.list_cluster_custom_object.return_value = node_metrics
        node_calls: list[dict[str, Any]] = []
        pod_calls: list[dict[str, Any]] = []
        monitor.core_v1.list_node.side_effect = _sliced(nodes, V1NodeList, node_calls)
        monitor.core_v1.list_pod_for_all_namespaces.side_effect = _sliced(
            pods, V1PodList, pod_calls
        )

        paged = await monitor.get_cluster_metrics()

        assert [call.get("_continue") for call in node_calls] == [None, "500", "1000"]
        assert [call.get("_continue") for call in pod_calls] == [
            None,
            "500",
            "1000",
            "1500",
            "2000",
        ]
        whole = _figures_from_whole_lists(node_metrics, nodes, pods, frozenset(job_namespaces))
        assert paged == whole
        assert repr(paged) == repr(whole)
        utilization, active_jobs, pending_pods, pending_requested = paged
        # Every figure counts something here, so the equality is not one of zeros.
        assert utilization.cpu > 0 and utilization.memory > 0 and utilization.gpu > 0
        assert active_jobs > 100 and pending_pods > 100
        assert pending_requested.cpu_vcpus > 0 and pending_requested.gpus > 0


class _PagesOnRequest:
    """A typed list call that builds each page when asked for it and keeps only weak references.

    ``alive_when_asked`` records, for each request, how many of the objects
    served before it (the pages and every node or pod on them) were still
    alive when it was made.
    """

    def __init__(
        self,
        kind: type[V1NodeList] | type[V1PodList],
        page_items: Callable[[int], list[Any]],
        pages: int,
    ) -> None:
        self.kind = kind
        self.page_items = page_items
        self.pages = pages
        self.served: list[weakref.ref[Any]] = []
        self.alive_when_asked: list[int] = []

    def alive(self) -> int:
        gc.collect()
        return sum(ref() is not None for ref in self.served)

    def __call__(self, **kwargs: Any) -> V1NodeList | V1PodList:
        self.alive_when_asked.append(self.alive())
        index = int(kwargs.get("_continue", "0"))
        following = {"continue": str(index + 1)} if index + 1 < self.pages else {}
        page = self.kind(items=self.page_items(index), metadata=V1ListMeta.from_dict(following))
        self.served.extend(weakref.ref(served) for served in (page, *page.items))
        return page


class TestOnePageAtATime:
    """A reading holds one page of nodes or pods: each is freed before the next is read."""

    @pytest.mark.asyncio
    async def test_no_node_or_pod_of_an_earlier_page_is_alive_when_a_page_is_read(self):
        monitor = _monitor()
        _serve(monitor)
        nodes = _PagesOnRequest(
            V1NodeList,
            lambda page: [_node(f"g{page}-{index}", gpus=2) for index in range(3)],
            pages=3,
        )
        pods = _PagesOnRequest(
            V1PodList,
            lambda page: [
                *(
                    _pod(f"j{page}-{index}", "gco-jobs", "Running", job=f"j{page}", gpus=1)
                    for index in range(4)
                ),
                _pod(f"wait-{page}", "gco-jobs", "Pending", job=f"j{page}"),
            ],
            pages=3,
        )
        monitor.core_v1.list_node.side_effect = nodes
        monitor.core_v1.list_pod_for_all_namespaces.side_effect = pods

        status = await monitor.get_health_status()

        assert nodes.alive_when_asked == [0, 0, 0]
        assert pods.alive_when_asked == [0, 0, 0]
        # Nor does any outlive the reading: it keeps figures, not objects.
        assert (nodes.alive(), pods.alive()) == (0, 0)
        # The figures are those of every page.
        utilization = status.resource_utilization
        assert (utilization.gpu_allocatable, utilization.gpu_requested) == (18, 12)
        assert (status.active_jobs, status.pending_pods) == (3, 3)


class TestAnObjectThatCannotBeCounted:
    """A node or pod without a field the API server always sets fails the reading.

    The reading fails as ``reading node and pod resources``, as it did when
    the figures were computed from the whole lists: no figure from the pages
    before the object is reported, and nothing after it is read.
    """

    @pytest.mark.parametrize("listing", ["nodes", "pods"])
    @pytest.mark.asyncio
    async def test_the_last_complete_reading_stands_in_then_the_status_is_unhealthy(
        self, listing: str
    ):
        clock = FakeClock()
        monitor = _monitor(clock=clock)
        _serve(
            monitor,
            pods=[_pod("w-0", "gco-jobs", "Pending"), _pod("w-1", "gco-jobs", "Pending")],
        )
        assert (await monitor.get_health_status()).pending_pods == 2
        calls: list[dict[str, Any]] = []
        if listing == "nodes":
            without_status = V1Node.from_dict({"metadata": {"name": "n2"}})
            monitor.core_v1.list_node.side_effect = _paged(
                [[_node("n1")], [without_status], [_node("n3")]], V1NodeList, calls
            )
        else:
            without_status = V1Pod.from_dict({"metadata": {"name": "w-1", "namespace": "gco-jobs"}})
            monitor.core_v1.list_pod_for_all_namespaces.side_effect = _paged(
                [
                    [_pod("w-0", "gco-jobs", "Pending")],
                    [without_status],
                    [_pod("w-2", "gco-jobs", "Pending")],
                ],
                V1PodList,
                calls,
            )
        pod_lists = monitor.core_v1.list_pod_for_all_namespaces.call_count
        clock.now += 10

        stale = await monitor.get_health_status()

        assert [call.get("_continue") for call in calls] == [None, "1"]
        if listing == "nodes":
            assert monitor.core_v1.list_pod_for_all_namespaces.call_count == pod_lists
        # The last complete reading, not the first page's one pending pod.
        assert stale.pending_pods == 2
        assert stale.message == f"Using the reading from 10s ago ({RESOURCES_FAILED})"

        clock.now += hm.LAST_GOOD_READING_MAX_AGE_SECONDS
        expired = await monitor.get_health_status()

        assert expired.status == "unhealthy"
        assert expired.message == f"Health check error: {RESOURCES_FAILED}"
        assert (expired.resource_utilization, expired.pending_pods) == (None, None)

    @pytest.mark.asyncio
    async def test_the_error_names_the_missing_field_for_the_log(self):
        monitor = _monitor()
        _serve(monitor, nodes=[_node("n1"), V1Node.from_dict({"metadata": {"name": "n2"}})])

        with pytest.raises(hm.ClusterReadError) as raised:
            await monitor.get_cluster_metrics()

        assert str(raised.value) == RESOURCES_FAILED
        assert isinstance(raised.value.cause, ObjectShapeError)
        assert str(raised.value.cause).startswith("node.status is missing")
        monitor.core_v1.list_pod_for_all_namespaces.assert_not_called()


class TestAFailedReadIsNeverHealthy:
    @pytest.mark.asyncio
    async def test_a_failed_pod_list_without_a_previous_reading_is_unhealthy(self):
        monitor = _monitor()
        _serve(monitor)
        monitor.core_v1.list_pod_for_all_namespaces.side_effect = TimeoutError("read timed out")

        status = await monitor.get_health_status()

        assert status.status == "unhealthy"
        assert status.message == "Health check error: listing pods failed"

    @pytest.mark.asyncio
    async def test_a_failed_node_list_without_a_previous_reading_is_unhealthy(self):
        monitor = _monitor()
        _serve(monitor)
        monitor.core_v1.list_node.side_effect = ApiException(status=403, reason="Forbidden")

        status = await monitor.get_health_status()

        assert status.status == "unhealthy"
        assert "listing nodes failed" in str(status.message)

    @pytest.mark.asyncio
    async def test_unreadable_metrics_are_a_failed_read(self):
        monitor = _monitor()
        _serve(monitor)
        monitor.metrics_v1beta1.list_cluster_custom_object.return_value = {"items": [{}]}

        status = await monitor.get_health_status()

        assert status.status == "unhealthy"
        assert "reading node and pod resources failed" in str(status.message)

    @pytest.mark.asyncio
    async def test_the_last_good_reading_stands_in_for_sixty_seconds(self):
        clock = FakeClock()
        monitor = _monitor(clock=clock)
        _serve(monitor, cpu_usage="1")  # 25% of 4 cores
        good = await monitor.get_health_status()
        assert good.status == "healthy"
        assert good.message is None

        monitor.core_v1.list_pod_for_all_namespaces.side_effect = TimeoutError("read timed out")
        clock.now += 30
        stale = await monitor.get_health_status()

        assert stale.status == "healthy"
        assert stale.resource_utilization == good.resource_utilization
        assert stale.message == "Using the reading from 30s ago (listing pods failed)"

        clock.now += hm.LAST_GOOD_READING_MAX_AGE_SECONDS - 30 + 1
        expired = await monitor.get_health_status()

        assert expired.status == "unhealthy"
        assert expired.message == "Health check error: listing pods failed"

    @pytest.mark.asyncio
    async def test_a_stale_reading_keeps_its_threshold_violations(self):
        clock = FakeClock()
        monitor = _monitor(clock=clock)
        _serve(monitor, cpu_usage="3600m")  # 90% of 4 cores
        await monitor.get_health_status()
        monitor.core_v1.list_node.side_effect = TimeoutError("read timed out")
        clock.now += 10

        status = await monitor.get_health_status()

        assert status.status == "unhealthy"
        assert status.message == (
            "Threshold violations: CPU: 90.0% > 80%; Using the reading from 10s ago "
            "(listing nodes failed)"
        )

    @pytest.mark.asyncio
    async def test_a_successful_read_renews_the_stand_in(self):
        clock = FakeClock()
        monitor = _monitor(clock=clock)
        _serve(monitor)
        await monitor.get_health_status()
        clock.now += 50
        await monitor.get_health_status()  # fresh reading at +50
        monitor.core_v1.list_pod_for_all_namespaces.side_effect = TimeoutError("read timed out")
        clock.now += 50  # 100 s after the first, 50 s after the latest

        status = await monitor.get_health_status()

        assert status.status == "healthy"
        assert "50s ago" in str(status.message)

    @pytest.mark.asyncio
    async def test_a_reading_that_cannot_be_judged_is_unhealthy(self):
        from gco.models import RequestedResources, ResourceUtilization

        monitor = _monitor()
        reading = (ResourceUtilization(1.0, 1.0, 0.0), -1, 0, RequestedResources(0.0, 0.0, 0))

        with patch.object(monitor, "get_cluster_metrics", return_value=reading):
            status = await monitor.get_health_status()

        assert status.status == "unhealthy"
        assert status.message == "Health check error: the health status could not be computed"


class TestOverCommitIsALegalReading:
    @pytest.mark.asyncio
    async def test_usage_above_allocatable_with_checks_disabled_is_healthy(self):
        monitor = _monitor(
            ResourceThresholds(cpu_threshold=-1, memory_threshold=-1, gpu_threshold=-1)
        )
        _serve(monitor, cpu_usage="4000m", nodes=[_node("n1", cpu="3920m")])

        status = await monitor.get_health_status()

        assert status.status == "healthy"
        assert status.resource_utilization.cpu == pytest.approx(102.04, abs=0.01)

    @pytest.mark.asyncio
    async def test_gpu_requests_above_allocatable_are_a_threshold_violation(self):
        monitor = _monitor()
        _serve(
            monitor,
            nodes=[_node("n1", gpus=4)],
            pods=[_pod("p", "gco-jobs", "Running", job="train", gpus=8)],
        )

        status = await monitor.get_health_status()

        assert status.status == "unhealthy"
        assert status.resource_utilization.gpu == 200.0
        assert status.message == "Threshold violations: GPU: 200.0% > 60%"


class TestGpuCounts:
    """The reading carries its GPU counts, which the percentage alone cannot tell apart."""

    @pytest.mark.parametrize(
        ("nodes", "pods", "counts", "percent"),
        [
            ([_node("n1"), _node("n2")], [_pod("web", "gco-jobs", "Running")], (0, 0), 0.0),
            ([_node("n1", gpus=4)], [_pod("wait", "gco-jobs", "Pending", gpus=2)], (4, 0), 0.0),
            (
                [_node("g1", gpus=1), _node("g2", gpus=1), _node("n1")],
                [
                    _pod("serve-0", "gco-inference", "Running", gpus=1),
                    _pod("serve-1", "gco-inference", "Running", gpus=1),
                ],
                (2, 2),
                100.0,
            ),
        ],
        ids=["no-gpu-nodes", "idle-gpus", "every-gpu-requested"],
    )
    @pytest.mark.asyncio
    async def test_allocatable_and_requested_gpus_come_with_the_percentage(
        self,
        nodes: list[V1Node],
        pods: list[V1Pod],
        counts: tuple[int, int],
        percent: float,
    ):
        monitor = _monitor()
        _serve(monitor, nodes=nodes, pods=pods)

        utilization = (await monitor.get_health_status()).resource_utilization

        assert (utilization.gpu_allocatable, utilization.gpu_requested) == counts
        assert utilization.gpu == percent
        # The percentage is the share the counts it travels with give.
        assert hm._gpu_percent(*counts) == percent

    @pytest.mark.asyncio
    async def test_a_status_without_a_reading_has_no_utilization_or_counts(self):
        """Zeros there would describe an idle cluster nobody measured."""
        monitor = _monitor()
        _serve(monitor, nodes=[_node("g1", gpus=1)])
        monitor.core_v1.list_node.side_effect = TimeoutError("read timed out")

        status = await monitor.get_health_status()

        assert status.status == "unhealthy"
        assert status.message == "Health check error: listing nodes failed"
        assert status.resource_utilization is None
        assert (status.active_jobs, status.pending_pods, status.pending_requested) == (
            None,
            None,
            None,
        )
        assert status.get_threshold_violations() == []
        assert status.is_healthy() is False

    @pytest.mark.asyncio
    async def test_a_reading_that_cannot_be_judged_has_no_utilization_either(self):
        from gco.models import RequestedResources, ResourceUtilization

        monitor = _monitor()
        reading = (ResourceUtilization(1.0, 1.0, 0.0), -1, 0, RequestedResources(0.0, 0.0, 0))
        with patch.object(monitor, "get_cluster_metrics", return_value=reading):
            status = await monitor.get_health_status()

        assert status.resource_utilization is None
        assert status.active_jobs is None


class TestActiveJobs:
    @pytest.mark.asyncio
    async def test_active_jobs_counts_jobs_in_the_job_namespaces(self):
        monitor = _monitor(job_namespaces=("gco-jobs", "team-a"))
        _serve(
            monitor,
            pods=[
                _pod("a-0", "gco-jobs", "Running", job="a"),
                _pod("a-1", "gco-jobs", "Running", job="a"),  # same Job
                _pod("b-0", "team-a", "Pending", job="b"),  # active: waiting to run
                _pod("c-0", "gco-jobs", "Succeeded", job="c"),  # finished
                _pod("web", "gco-jobs", "Running"),  # not owned by a Job
                _pod("rotate", "monitoring", "Running", job="rotate"),  # not a job namespace
                _pod("sys", "kube-system", "Running", job="sys"),
            ],
        )

        status = await monitor.get_health_status()

        assert status.active_jobs == 2
        assert status.pending_pods == 1

    def test_job_namespaces_come_from_allowed_namespaces(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_NAMESPACES", "team-a, team-b,,")
        assert _monitor(job_namespaces=None).job_namespaces == {"team-a", "team-b"}
        monkeypatch.delenv("ALLOWED_NAMESPACES")
        assert _monitor(job_namespaces=None).job_namespaces == {"gco-jobs", "default"}
