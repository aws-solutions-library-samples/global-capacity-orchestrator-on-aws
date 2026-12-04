"""One complete cluster reading per health refresh
(`gco/services/health_monitor.py`), driven with `V1Node` / `V1Pod` objects
built from wire JSON: a refresh reads metrics-server once and lists nodes and
pods once each, 500 objects a page with every page counted (a Job whose pods
span pages counts once), the pod list asking only for pods that have not
finished (`status.phase!=Succeeded,status.phase!=Failed`), concurrent callers
share one refresh (and a cancelled caller does not cancel it), a failed read is
never healthy, nor is a failed page counted as part of a list — the last
complete reading stands in for up to 60 seconds with a message naming the
failed read and its age, then the status is unhealthy naming the read —
utilization above 100% (over-commit) is judged against the thresholds instead
of failing validation, and `active_jobs` counts distinct Jobs with a pending or
running pod in the job namespaces (`ALLOWED_NAMESPACES`).

Drives ``HealthMonitor.get_health_status`` with typed node and pod objects
(``V1Node.from_dict`` / ``V1Pod.from_dict`` from wire JSON) behind mocked API
clients. Pins that a refresh reads metrics-server once and lists nodes and pods
once each, a page at a time, that concurrent callers share one refresh, that a
failed read is never reported as healthy (the last complete reading stands in
for up to 60 seconds, after which the status is unhealthy and names the failed
read), that utilization above 100% (over-commit) is a legal reading judged
against the thresholds instead of a validation error, that a reading carries
its allocatable and requested GPU counts (no GPU nodes and idle GPUs both read
0%), and that ``active_jobs`` counts Jobs, not pods, in the job namespaces.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from kubernetes import config as k8s_config
from kubernetes.client.exceptions import ApiException
from kubernetes.client.models import V1ListMeta, V1Node, V1NodeList, V1Pod, V1PodList

from gco.models import ResourceThresholds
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
        # The helper the reading shares agrees with it.
        assert monitor._calculate_gpu_utilization(nodes, pods) == percent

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
