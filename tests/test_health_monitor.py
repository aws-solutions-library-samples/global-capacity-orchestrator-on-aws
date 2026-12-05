"""
Tests for gco/services/health_monitor.HealthMonitor.

Covers construction against a patched kubernetes.config — in-cluster
config preferred with fallback to kubeconfig — plus a node's allocatable
memory in every unit (Ki/Mi/Gi/Ti, k/M/G, bytes, empty) and the broader
health-calculation surface: CPU, memory and GPU utilization of a reading,
and the active Jobs and pending pods its pod totals count.
Uses a shared mock_k8s_config fixture that replaces both the config
loader and the kubernetes client, so tests never touch a real cluster.
"""

from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from kubernetes import config as k8s_config

from gco.models import RequestedResources, ResourceThresholds, ResourceUtilization
from gco.services.health_monitor import (
    ClusterReadError,
    HealthMonitor,
    _add_each,
    _NodeTotals,
    _PodTotals,
    create_health_monitor_from_env,
)


def _allocatable_memory(memory: object) -> int:
    """The bytes a node whose allocatable memory is ``memory`` adds to a reading."""
    totals = _NodeTotals()
    _add_each(totals.add, [SimpleNamespace(status=SimpleNamespace(allocatable={"memory": memory}))])
    return totals.memory_bytes


def _pod_totals(monitor: HealthMonitor, pods: Iterable[Any]) -> _PodTotals:
    """What a reading keeps of ``pods``, listed as one page."""
    totals = _PodTotals(monitor.job_namespaces)
    _add_each(totals.add, pods)
    return totals


def _pod_counts(monitor: HealthMonitor, pods: Iterable[Any]) -> tuple[int, int]:
    """``(active_jobs, pending_pods)`` a reading counts from ``pods``."""
    totals = _pod_totals(monitor, pods)
    return totals.active_jobs, totals.pending_pods


async def _utilization(
    monitor: HealthMonitor,
    node_metrics: dict[str, Any],
    nodes: Iterable[Any],
    pods: Iterable[Any] = (),
) -> ResourceUtilization:
    """The utilization a reading of these node metrics, nodes and pods reports."""
    monitor._get_node_metrics = AsyncMock(return_value=node_metrics)
    monitor.core_v1.list_node.return_value = SimpleNamespace(items=list(nodes))
    monitor.core_v1.list_pod_for_all_namespaces.return_value = SimpleNamespace(items=list(pods))
    utilization, *_counts = await monitor.get_cluster_metrics()
    return utilization


@pytest.fixture
def thresholds():
    """Create test thresholds."""
    return ResourceThresholds(cpu_threshold=80, memory_threshold=85, gpu_threshold=90)


@pytest.fixture
def mock_k8s_config():
    """Mock Kubernetes configuration loading."""
    with patch("gco.services.health_monitor.config") as mock_config:
        # Use the real ConfigException class for proper exception handling
        mock_config.ConfigException = k8s_config.ConfigException
        mock_config.load_incluster_config.side_effect = k8s_config.ConfigException("Not in cluster")
        mock_config.load_kube_config.return_value = None
        yield mock_config


@pytest.fixture
def health_monitor(mock_k8s_config, thresholds):
    """Create HealthMonitor with mocked Kubernetes clients."""
    with patch("gco.services.health_monitor.client"):
        monitor = HealthMonitor(
            cluster_id="test-cluster", region="us-east-1", thresholds=thresholds
        )
        return monitor


class TestHealthMonitorInit:
    """Tests for HealthMonitor initialization."""

    def test_init_with_valid_params(self, mock_k8s_config, thresholds):
        """Test initialization with valid parameters."""
        with patch("gco.services.health_monitor.client"):
            monitor = HealthMonitor(
                cluster_id="test-cluster", region="us-east-1", thresholds=thresholds
            )
            assert monitor.cluster_id == "test-cluster"
            assert monitor.region == "us-east-1"
            assert monitor.thresholds == thresholds

    def test_init_loads_incluster_config_first(self, thresholds):
        """Test that in-cluster config is tried first."""
        with (
            patch("gco.services.health_monitor.config") as mock_config,
            patch("gco.services.health_monitor.client"),
        ):
            mock_config.ConfigException = k8s_config.ConfigException
            mock_config.load_incluster_config.return_value = None
            HealthMonitor("test", "us-east-1", thresholds)
            mock_config.load_incluster_config.assert_called_once()

    def test_init_falls_back_to_kubeconfig(self, thresholds):
        """Test fallback to local kubeconfig."""
        with (
            patch("gco.services.health_monitor.config") as mock_config,
            patch("gco.services.health_monitor.client"),
        ):
            mock_config.ConfigException = k8s_config.ConfigException
            mock_config.load_incluster_config.side_effect = k8s_config.ConfigException(
                "Not in cluster"
            )
            mock_config.load_kube_config.return_value = None
            HealthMonitor("test", "us-east-1", thresholds)
            mock_config.load_kube_config.assert_called_once()


class TestMemoryParsing:
    """A node's allocatable memory, in any unit, counts in bytes."""

    def test_parse_ki(self, health_monitor):
        """Test parsing Ki units."""
        assert _allocatable_memory("1024Ki") == 1024 * 1024

    def test_parse_mi(self, health_monitor):
        """Test parsing Mi units."""
        assert _allocatable_memory("512Mi") == 512 * 1024 * 1024

    def test_parse_gi(self, health_monitor):
        """Test parsing Gi units."""
        assert _allocatable_memory("4Gi") == 4 * 1024 * 1024 * 1024

    def test_parse_ti(self, health_monitor):
        """Test parsing Ti units."""
        assert _allocatable_memory("1Ti") == 1024 * 1024 * 1024 * 1024

    def test_parse_decimal_k(self, health_monitor):
        """Test parsing decimal k units."""
        assert _allocatable_memory("1000k") == 1000 * 1000

    def test_parse_decimal_m(self, health_monitor):
        """Test parsing decimal M units."""
        assert _allocatable_memory("500M") == 500 * 1000 * 1000

    def test_parse_decimal_g(self, health_monitor):
        """Test parsing decimal G units."""
        assert _allocatable_memory("2G") == 2 * 1000 * 1000 * 1000

    def test_parse_bytes(self, health_monitor):
        """Test parsing raw bytes."""
        assert _allocatable_memory("1048576") == 1048576

    def test_parse_empty(self, health_monitor):
        """Test parsing empty string."""
        assert _allocatable_memory("") == 0

    def test_parse_none(self, health_monitor):
        """Test parsing None."""
        assert _allocatable_memory(None) == 0


class TestCpuCalculation:
    """Tests for CPU utilization calculation."""

    @pytest.mark.asyncio
    async def test_calculate_cpu_utilization_normal(self, health_monitor):
        """Test CPU calculation with normal values."""
        mock_node = MagicMock()
        mock_node.metadata.name = "node-1"
        mock_node.status.allocatable = {"cpu": "4000m"}

        # Node metrics showing 50% usage
        node_metrics = {
            "items": [{"metadata": {"name": "node-1"}, "usage": {"cpu": "2000m", "memory": "0"}}]
        }

        utilization = await _utilization(health_monitor, node_metrics, [mock_node])
        assert utilization.cpu == 50.0

    @pytest.mark.asyncio
    async def test_calculate_cpu_utilization_nanocores(self, health_monitor):
        """Test CPU calculation with nanocores."""
        mock_node = MagicMock()
        mock_node.metadata.name = "node-1"
        mock_node.status.allocatable = {"cpu": "4"}  # 4 cores = 4000m

        # 1 billion nanocores = 1000 millicores = 1 core
        node_metrics = {
            "items": [
                {"metadata": {"name": "node-1"}, "usage": {"cpu": "1000000000n", "memory": "0"}}
            ]
        }

        utilization = await _utilization(health_monitor, node_metrics, [mock_node])
        assert utilization.cpu == 25.0  # 1 core out of 4

    @pytest.mark.asyncio
    async def test_calculate_cpu_utilization_empty_metrics(self, health_monitor):
        """Test CPU calculation with empty metrics."""
        utilization = await _utilization(health_monitor, {"items": []}, [])
        assert utilization.cpu == 0.0


class TestMemoryCalculation:
    """Tests for memory utilization calculation."""

    @pytest.mark.asyncio
    async def test_calculate_memory_utilization_normal(self, health_monitor):
        """Test memory calculation with normal values."""
        mock_node = MagicMock()
        mock_node.status.allocatable = {"memory": "8Gi"}

        node_metrics = {"items": [{"usage": {"cpu": "0", "memory": "4Gi"}}]}

        utilization = await _utilization(health_monitor, node_metrics, [mock_node])
        assert utilization.memory == 50.0

    @pytest.mark.asyncio
    async def test_calculate_memory_utilization_empty(self, health_monitor):
        """Test memory calculation with empty metrics."""
        utilization = await _utilization(health_monitor, {"items": []}, [])
        assert utilization.memory == 0.0


class TestHealthStatus:
    """Tests for health status determination."""

    @pytest.mark.asyncio
    async def test_healthy_status_within_thresholds(self, health_monitor):
        """Test healthy status when all metrics within thresholds."""
        # Mock get_cluster_metrics to return values within thresholds
        health_monitor.get_cluster_metrics = AsyncMock(
            return_value=(
                ResourceUtilization(cpu=50.0, memory=60.0, gpu=30.0),
                5,  # active_jobs
                0,  # pending_pods
                RequestedResources(cpu_vcpus=0.0, memory_gb=0.0),
            )
        )

        status = await health_monitor.get_health_status()

        assert status.status == "healthy"
        assert status.is_healthy()
        assert status.message is None

    @pytest.mark.asyncio
    async def test_unhealthy_status_cpu_exceeded(self, health_monitor):
        """Test unhealthy status when CPU exceeds threshold."""
        health_monitor.get_cluster_metrics = AsyncMock(
            return_value=(
                ResourceUtilization(cpu=90.0, memory=60.0, gpu=30.0),
                5,
                0,
                RequestedResources(cpu_vcpus=0.0, memory_gb=0.0),
            )
        )

        status = await health_monitor.get_health_status()

        assert status.status == "unhealthy"
        assert not status.is_healthy()
        assert "CPU" in status.message

    @pytest.mark.asyncio
    async def test_unhealthy_status_memory_exceeded(self, health_monitor):
        """Test unhealthy status when memory exceeds threshold."""
        health_monitor.get_cluster_metrics = AsyncMock(
            return_value=(
                ResourceUtilization(cpu=50.0, memory=95.0, gpu=30.0),
                5,
                0,
                RequestedResources(cpu_vcpus=0.0, memory_gb=0.0),
            )
        )

        status = await health_monitor.get_health_status()

        assert status.status == "unhealthy"
        assert "Memory" in status.message

    @pytest.mark.asyncio
    async def test_unhealthy_status_gpu_exceeded(self, health_monitor):
        """Test unhealthy status when GPU exceeds threshold."""
        health_monitor.get_cluster_metrics = AsyncMock(
            return_value=(
                ResourceUtilization(cpu=50.0, memory=60.0, gpu=95.0),
                5,
                0,
                RequestedResources(cpu_vcpus=0.0, memory_gb=0.0),
            )
        )

        status = await health_monitor.get_health_status()

        assert status.status == "unhealthy"
        assert "GPU" in status.message

    @pytest.mark.asyncio
    async def test_unhealthy_status_multiple_violations(self, health_monitor):
        """Test unhealthy status with multiple threshold violations."""
        health_monitor.get_cluster_metrics = AsyncMock(
            return_value=(
                ResourceUtilization(cpu=90.0, memory=95.0, gpu=30.0),
                5,
                0,
                RequestedResources(cpu_vcpus=0.0, memory_gb=0.0),
            )
        )

        status = await health_monitor.get_health_status()

        assert status.status == "unhealthy"
        assert "CPU" in status.message
        assert "Memory" in status.message

    @pytest.mark.asyncio
    async def test_unhealthy_on_error(self, health_monitor):
        """Test unhealthy status returned on error."""
        health_monitor.get_cluster_metrics = AsyncMock(side_effect=Exception("API error"))

        status = await health_monitor.get_health_status()

        assert status.status == "unhealthy"
        assert "Health check error" in status.message


class TestMetricsCaching:
    """Tests for metrics caching behavior."""

    @pytest.mark.asyncio
    async def test_metrics_cached(self, health_monitor):
        """Test that metrics are cached."""
        mock_metrics = {"items": []}
        health_monitor.metrics_v1beta1.list_cluster_custom_object = MagicMock(
            return_value=mock_metrics
        )

        # First call
        await health_monitor._get_node_metrics()

        # Second call should use cache
        await health_monitor._get_node_metrics()

        # Should only be called once due to caching
        assert health_monitor.metrics_v1beta1.list_cluster_custom_object.call_count == 1

    @pytest.mark.asyncio
    async def test_cache_expires(self, health_monitor):
        """Test that cache expires after duration."""
        mock_metrics = {"items": []}
        health_monitor.metrics_v1beta1.list_cluster_custom_object = MagicMock(
            return_value=mock_metrics
        )
        health_monitor._cache_duration = 0  # Expire immediately

        # First call
        await health_monitor._get_node_metrics()

        # Second call should fetch fresh data
        await health_monitor._get_node_metrics()

        # Should be called twice since cache expired
        assert health_monitor.metrics_v1beta1.list_cluster_custom_object.call_count == 2


class TestCreateFromEnv:
    """Tests for create_health_monitor_from_env factory function."""

    def test_create_from_env_defaults(self):
        """Test creation with default environment values."""
        with patch("gco.services.health_monitor.config") as mock_config:
            mock_config.ConfigException = k8s_config.ConfigException
            mock_config.load_incluster_config.side_effect = k8s_config.ConfigException(
                "Not in cluster"
            )
            mock_config.load_kube_config.return_value = None
            with (
                patch("gco.services.health_monitor.client"),
                patch.dict("os.environ", {}, clear=True),
            ):
                monitor = create_health_monitor_from_env()

                assert monitor.cluster_id == "unknown-cluster"
                assert monitor.region == "unknown-region"
                assert monitor.thresholds.cpu_threshold == 80
                assert monitor.thresholds.memory_threshold == 80
                assert monitor.thresholds.gpu_threshold == 60
                assert monitor.thresholds.pending_pods_threshold == 10
                assert monitor.thresholds.pending_requested_cpu_vcpus == 100
                assert monitor.thresholds.pending_requested_memory_gb == 200

    def test_create_from_env_custom_values(self):
        """Test creation with custom environment values."""
        env_vars = {
            "CLUSTER_NAME": "my-cluster",
            "REGION": "eu-west-1",
            "CPU_THRESHOLD": "70",
            "MEMORY_THRESHOLD": "75",
            "GPU_THRESHOLD": "80",
            "PENDING_PODS_THRESHOLD": "20",
            "PENDING_REQUESTED_CPU_VCPUS": "50",
            "PENDING_REQUESTED_MEMORY_GB": "100",
        }

        with patch("gco.services.health_monitor.config") as mock_config:
            mock_config.ConfigException = k8s_config.ConfigException
            mock_config.load_incluster_config.side_effect = k8s_config.ConfigException(
                "Not in cluster"
            )
            mock_config.load_kube_config.return_value = None
            with (
                patch("gco.services.health_monitor.client"),
                patch.dict("os.environ", env_vars, clear=True),
            ):
                monitor = create_health_monitor_from_env()

                assert monitor.cluster_id == "my-cluster"
                assert monitor.region == "eu-west-1"
                assert monitor.thresholds.cpu_threshold == 70
                assert monitor.thresholds.memory_threshold == 75
                assert monitor.thresholds.gpu_threshold == 80
                assert monitor.thresholds.pending_pods_threshold == 20
                assert monitor.thresholds.pending_requested_cpu_vcpus == 50
                assert monitor.thresholds.pending_requested_memory_gb == 100


class TestActiveJobsCount:
    """Tests for active jobs counting."""

    def test_count_running_pods(self, health_monitor):
        """Active jobs are distinct Jobs with a pending or running pod, not pods."""
        health_monitor.job_namespaces = frozenset({"default", "gco-jobs"})
        job_a = [MagicMock(kind="Job", uid="uid-a")]
        mock_pod1 = MagicMock()
        mock_pod1.metadata.namespace = "default"
        mock_pod1.metadata.owner_references = job_a
        mock_pod1.status.phase = "Running"
        mock_pod2 = MagicMock()
        mock_pod2.metadata.namespace = "default"
        mock_pod2.metadata.owner_references = job_a  # a second pod of the same Job
        mock_pod2.status.phase = "Running"
        mock_pod3 = MagicMock()
        mock_pod3.metadata.namespace = "gco-jobs"
        mock_pod3.metadata.owner_references = [MagicMock(kind="Job", uid="uid-b")]
        mock_pod3.status.phase = "Pending"
        mock_pod4 = MagicMock()
        mock_pod4.metadata.namespace = "gco-jobs"
        mock_pod4.metadata.owner_references = [MagicMock(kind="ReplicaSet", uid="uid-rs")]
        mock_pod4.status.phase = "Running"

        active, pending = _pod_counts(health_monitor, [mock_pod1, mock_pod2, mock_pod3, mock_pod4])

        assert active == 2  # Jobs a and b
        assert pending == 1

    def test_exclude_system_namespaces(self, health_monitor):
        """System namespace pods are excluded even when listed as job namespaces."""
        health_monitor.job_namespaces = frozenset({"kube-system", "default"})
        mock_pod1 = MagicMock()
        mock_pod1.metadata.namespace = "kube-system"
        mock_pod1.metadata.owner_references = [MagicMock(kind="Job", uid="uid-sys")]
        mock_pod1.status.phase = "Running"
        mock_pod2 = MagicMock()
        mock_pod2.metadata.namespace = "default"
        mock_pod2.metadata.owner_references = [MagicMock(kind="Job", uid="uid-a")]
        mock_pod2.status.phase = "Running"

        active, _pending = _pod_counts(health_monitor, [mock_pod1, mock_pod2])

        assert active == 1  # Only non-system namespace pod


class TestGpuCalculation:
    """Tests for GPU utilization calculation."""

    @pytest.mark.asyncio
    async def test_calculate_gpu_utilization_normal(self, health_monitor):
        """Test GPU calculation with normal values."""
        # Mock nodes with GPU capacity
        mock_node = MagicMock()
        mock_node.status.allocatable = {"nvidia.com/gpu": "4"}

        # Mock pods with GPU requests
        mock_pod = MagicMock()
        mock_pod.status.phase = "Running"
        mock_container = MagicMock()
        mock_container.resources = MagicMock()
        mock_container.resources.requests = {"nvidia.com/gpu": "2"}
        mock_pod.spec.containers = [mock_container]

        utilization = await _utilization(health_monitor, {"items": []}, [mock_node], [mock_pod])
        assert utilization.gpu == 50.0  # 2 out of 4 GPUs

    @pytest.mark.asyncio
    async def test_calculate_gpu_utilization_no_gpus(self, health_monitor):
        """Test GPU calculation with no GPUs in cluster."""
        mock_node = MagicMock()
        mock_node.status.allocatable = {}  # No GPUs

        utilization = await _utilization(health_monitor, {"items": []}, [mock_node])
        assert utilization.gpu == 0.0

    @pytest.mark.asyncio
    async def test_calculate_gpu_utilization_no_requests(self, health_monitor):
        """Test GPU calculation with no GPU requests."""
        mock_node = MagicMock()
        mock_node.status.allocatable = {"nvidia.com/gpu": "4"}

        # Pod without GPU requests
        mock_pod = MagicMock()
        mock_pod.status.phase = "Running"
        mock_container = MagicMock()
        mock_container.resources = MagicMock()
        mock_container.resources.requests = {}
        mock_pod.spec.containers = [mock_container]

        utilization = await _utilization(health_monitor, {"items": []}, [mock_node], [mock_pod])
        assert utilization.gpu == 0.0

    @pytest.mark.asyncio
    async def test_calculate_gpu_utilization_non_running_pods(self, health_monitor):
        """Test GPU calculation excludes non-running pods."""
        mock_node = MagicMock()
        mock_node.status.allocatable = {"nvidia.com/gpu": "4"}

        # Pending pod with GPU request
        mock_pod = MagicMock()
        mock_pod.status.phase = "Pending"
        mock_container = MagicMock()
        mock_container.resources = MagicMock()
        mock_container.resources.requests = {"nvidia.com/gpu": "2"}
        mock_pod.spec.containers = [mock_container]

        utilization = await _utilization(health_monitor, {"items": []}, [mock_node], [mock_pod])
        assert utilization.gpu == 0.0  # Pending pods don't count

    @pytest.mark.asyncio
    async def test_calculate_gpu_utilization_error(self, health_monitor):
        """A failed read fails the whole reading; it is never turned into zeros."""
        health_monitor._get_node_metrics = AsyncMock(return_value={"items": []})
        health_monitor.core_v1.list_node.side_effect = Exception("API error")
        with pytest.raises(ClusterReadError, match=r"^listing nodes failed$") as raised:
            await health_monitor.get_cluster_metrics()
        assert str(raised.value.cause) == "API error"


class TestClusterMetrics:
    """Tests for get_cluster_metrics method."""

    @pytest.mark.asyncio
    async def test_get_cluster_metrics_success(self, health_monitor):
        """Every figure of a reading, from the node metrics, the nodes and the pods."""
        health_monitor.job_namespaces = frozenset({"gco-jobs"})

        def node(cpu: str, memory: str, gpus: str) -> SimpleNamespace:
            allocatable = {"cpu": cpu, "memory": memory, "nvidia.com/gpu": gpus}
            return SimpleNamespace(status=SimpleNamespace(allocatable=allocatable))

        def pod(phase: str, job: str, requests: dict[str, str]) -> SimpleNamespace:
            container = SimpleNamespace(resources=SimpleNamespace(requests=requests))
            return SimpleNamespace(
                metadata=SimpleNamespace(
                    namespace="gco-jobs",
                    owner_references=[SimpleNamespace(kind="Job", uid=f"uid-{job}")],
                ),
                spec=SimpleNamespace(containers=[container]),
                status=SimpleNamespace(phase=phase),
            )

        node_metrics = {
            "items": [
                {"usage": {"cpu": "2", "memory": "2Gi"}},
                {"usage": {"cpu": "3", "memory": "4Gi"}},
            ]
        }
        nodes = [node("4", "4Gi", "4"), node("6", "6Gi", "6")]
        pods = [
            pod("Pending", "j0", {"cpu": "2", "memory": "4Gi"}),
            pod("Pending", "j1", {"cpu": "3", "memory": "6Gi"}),
            pod("Running", "j2", {"cpu": "1", "nvidia.com/gpu": "3"}),
            *(pod("Running", f"j{index}", {"cpu": "1"}) for index in range(3, 10)),
        ]
        health_monitor._get_node_metrics = AsyncMock(return_value=node_metrics)
        health_monitor.core_v1.list_node.return_value = SimpleNamespace(items=nodes)
        health_monitor.core_v1.list_pod_for_all_namespaces.return_value = SimpleNamespace(
            items=pods
        )

        (
            utilization,
            active_jobs,
            pending_pods,
            pending_requested,
        ) = await health_monitor.get_cluster_metrics()

        assert utilization.cpu == 50.0
        assert utilization.memory == 60.0
        # 3 of 10 GPUs, counted once and carried with the percentage.
        assert utilization.gpu == 30.0
        assert (utilization.gpu_allocatable, utilization.gpu_requested) == (10, 3)
        assert health_monitor.core_v1.list_node.call_count == 1
        assert health_monitor.core_v1.list_pod_for_all_namespaces.call_count == 1
        assert active_jobs == 10
        assert pending_pods == 2
        assert pending_requested.cpu_vcpus == 5.0
        assert pending_requested.memory_gb == 10.0

    @pytest.mark.asyncio
    async def test_get_cluster_metrics_error(self, health_monitor):
        """Test getting cluster metrics re-raises errors so health status is unhealthy."""
        health_monitor._get_node_metrics = AsyncMock(side_effect=Exception("API error"))

        # Should re-raise so get_health_status returns "unhealthy"
        with pytest.raises(ClusterReadError, match="metrics-server failed") as raised:
            await health_monitor.get_cluster_metrics()
        assert str(raised.value.cause) == "API error"


class TestCpuParsingEdgeCases:
    """Tests for CPU parsing edge cases."""

    @pytest.mark.asyncio
    async def test_calculate_cpu_with_microcores(self, health_monitor):
        """Test CPU calculation with microcores (u suffix)."""
        mock_node = MagicMock()
        mock_node.metadata.name = "node-1"
        mock_node.status.allocatable = {"cpu": "4000m"}

        # 1 million microcores = 1000 millicores = 1 core
        node_metrics = {
            "items": [{"metadata": {"name": "node-1"}, "usage": {"cpu": "1000000u", "memory": "0"}}]
        }

        utilization = await _utilization(health_monitor, node_metrics, [mock_node])
        assert utilization.cpu == 25.0  # 1 core out of 4

    @pytest.mark.asyncio
    async def test_calculate_cpu_with_cores(self, health_monitor):
        """Test CPU calculation with whole cores."""
        mock_node = MagicMock()
        mock_node.metadata.name = "node-1"
        mock_node.status.allocatable = {"cpu": "4"}  # 4 cores

        node_metrics = {
            "items": [{"metadata": {"name": "node-1"}, "usage": {"cpu": "2", "memory": "0"}}]
        }

        utilization = await _utilization(health_monitor, node_metrics, [mock_node])
        assert utilization.cpu == 50.0  # 2 cores out of 4


class TestNodeMetricsApiException:
    """Tests for node metrics API exception handling."""

    @pytest.mark.asyncio
    async def test_get_node_metrics_api_exception(self, health_monitor):
        """Test node metrics re-raises API exception and invalidates cache."""
        from kubernetes.client.rest import ApiException

        health_monitor.metrics_v1beta1.list_cluster_custom_object = MagicMock(
            side_effect=ApiException(status=500, reason="Internal Server Error")
        )

        with pytest.raises(ApiException):
            await health_monitor._get_node_metrics()

        # Cache should be invalidated
        assert health_monitor._cached_metrics is None
        assert health_monitor._last_metrics_time is None


class TestActiveJobsEdgeCases:
    """Tests for active jobs counting edge cases."""

    def test_exclude_kube_public_namespace(self, health_monitor):
        """kube-public pods never count, even when listed as a job namespace."""
        health_monitor.job_namespaces = frozenset({"kube-public"})
        mock_pod = MagicMock()
        mock_pod.metadata.namespace = "kube-public"
        mock_pod.metadata.owner_references = [MagicMock(kind="Job", uid="uid-1")]
        mock_pod.status.phase = "Pending"

        assert _pod_counts(health_monitor, [mock_pod]) == (0, 0)

    def test_exclude_kube_node_lease_namespace(self, health_monitor):
        """kube-node-lease pods never count, even when listed as a job namespace."""
        health_monitor.job_namespaces = frozenset({"kube-node-lease"})
        mock_pod = MagicMock()
        mock_pod.metadata.namespace = "kube-node-lease"
        mock_pod.metadata.owner_references = [MagicMock(kind="Job", uid="uid-1")]
        mock_pod.status.phase = "Pending"

        assert _pod_counts(health_monitor, [mock_pod]) == (0, 0)

    @pytest.mark.asyncio
    async def test_active_jobs_count_error(self, health_monitor):
        """A failed read fails the whole reading; it is never turned into zeros."""
        health_monitor._get_node_metrics = AsyncMock(return_value={"items": []})
        health_monitor.core_v1.list_pod_for_all_namespaces.side_effect = Exception("API error")
        with pytest.raises(ClusterReadError, match=r"^listing pods failed$") as raised:
            await health_monitor.get_cluster_metrics()
        assert str(raised.value.cause) == "API error"


class TestHealthStatusEdgeCases:
    """Tests for health status edge cases."""

    @pytest.mark.asyncio
    async def test_healthy_at_exact_threshold(self, health_monitor):
        """Test healthy status when exactly at threshold."""
        health_monitor.get_cluster_metrics = AsyncMock(
            return_value=(
                ResourceUtilization(cpu=80.0, memory=85.0, gpu=90.0),
                5,
                0,
                RequestedResources(cpu_vcpus=0.0, memory_gb=0.0, gpus=0),
            )
        )

        status = await health_monitor.get_health_status()

        # At threshold should still be healthy (<=)
        assert status.status == "healthy"

    @pytest.mark.asyncio
    async def test_unhealthy_just_over_threshold(self, health_monitor):
        """Test unhealthy status when just over threshold."""
        health_monitor.get_cluster_metrics = AsyncMock(
            return_value=(
                ResourceUtilization(cpu=80.1, memory=60.0, gpu=30.0),
                5,
                0,
                RequestedResources(cpu_vcpus=0.0, memory_gb=0.0, gpus=0),
            )
        )

        status = await health_monitor.get_health_status()

        assert status.status == "unhealthy"
        assert "CPU" in status.message
