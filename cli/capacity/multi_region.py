"""Multi-region capacity checking and weighted scoring."""

from __future__ import annotations

import logging
import math
import statistics
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any

import boto3
from botocore.exceptions import ClientError

from cli.config import GCOConfig, get_config
from gco.services.structured_logging import sanitize_log_value

from . import blocks
from .backends import (
    BACKEND_EKS,
    BACKEND_HYPERPOD,
    BACKEND_PCS,
    BACKENDS,
    HyperpodCapacity,
    NoEligibleRegionError,
    PcsCapacity,
    ec2_equivalent,
    hyperpod_capacity,
    ml_instance_type,
    pcs_capacity,
    sum_gpus,
)
from .checker import CapacityChecker
from .data_locality import (
    DEFAULT_DATA_WEIGHT,
    PRICE_LIST_REGION,
    DataInput,
    DataPlacement,
    TransferPriceList,
    plan_data_placement,
)
from .data_movement import UNKNOWN, MovementCheck, load_movement_policy
from .launch_outlook import LaunchOutlook, LaunchOutlookReader, outlook_reason
from .models import CapacityCheckError

logger = logging.getLogger(__name__)

#: boto3.Session.client() is not thread-safe, and the capacity advisor reads
#: several Regions' telemetry at once; every client is created under this lock.
_CLIENT_LOCK = threading.Lock()
_TELEMETRY_MISSING_SIGNAL_PENALTY = 1000.0
_SCORED_TELEMETRY_SIGNALS = frozenset({"queue", "gpu", "jobs"})
#: Sorts a CloudWatch datapoint without a timestamp before every real one.
_OLDEST_TIMESTAMP = datetime.min.replace(tzinfo=UTC)
#: The health monitor publishes the Region's active Job count (Jobs in the job
#: namespaces with a pending or running pod) every 30 seconds.
_ACTIVE_JOBS_NAMESPACE = "GCO/HealthMonitor"
_ACTIVE_JOBS_METRIC = "ActiveJobs"
#: The same monitor's share of the cluster's allocatable GPUs that pods have
#: requested. It is published for every cluster (0 when the cluster has no GPU
#: nodes), so it stands in when Container Insights has no GPU utilization
#: series: a cluster with no GPU nodes, or GPU nodes the CloudWatch add-on's
#: DCGM exporter does not run on.
_GPU_ALLOCATION_METRIC = "ClusterGpuUtilization"
#: The GPU counts behind that share, from the same monitor: the GPUs the nodes
#: report as allocatable and the GPUs running pods request. The share is 0 both
#: without GPU nodes and with idle GPUs; the counts tell the two apart.
_GPU_ALLOCATABLE_METRIC = "ClusterGpuAllocatable"
_GPU_REQUESTED_METRIC = "ClusterGpuRequested"
#: Why a Region without GPU nodes is still a fit for GPU work. It scores as
#: uncontended (0% GPU use): EKS Auto Mode launches GPU nodes when a pod asks.
NO_GPU_NODES_REASON = "no GPU nodes running (Auto Mode launches them on demand)"
#: The regional API route the PCS ranking reads Slurm's queue from.
_SLURM_STATUS_PATH = "/api/v1/slurm/status"
#: The regional API route the PCS ranking reads each Slurm node's state from.
_SLURM_NODES_PATH = "/api/v1/slurm/nodes"
#: The weighted ranking's signal weights (:func:`compute_weighted_score`), which sum to 1.
DEFAULT_SIGNAL_WEIGHTS: Mapping[str, float] = MappingProxyType(
    {
        "spot_placement": 0.25,
        "spot_price": 0.20,
        "queue_depth": 0.20,
        "gpu_utilization": 0.15,
        "running_jobs": 0.10,
        "capacity_blocks": 0.10,
    }
)
#: The simple ranking scores load points (queue depth x 10 + GPU % + running
#: jobs x 5) where the weighted ranking's score runs 0 to 1. GPU utilization is
#: the signal both score linearly (all GPUs busy adds 100 points to one and
#: 0.15 to the other), so the data term, a share of the weighted scale, is
#: converted to points at that rate: a data weight means the same in both.
SIMPLE_POINTS_PER_WEIGHT = 100 / DEFAULT_SIGNAL_WEIGHTS["gpu_utilization"]


def _missing_scored_signal_count(capacity: RegionCapacity) -> int:
    """Return the number of unavailable signals used for placement scoring."""
    return len(_SCORED_TELEMETRY_SIGNALS.intersection(capacity.unavailable_signals))


def _simple_entry(cap: RegionCapacity) -> dict[str, Any]:
    """One Region of the simple ranking's ``all_regions``."""
    return {
        "region": cap.region,
        "score": cap.recommendation_score,
        "queue_depth": cap.queue_depth,
        "gpu_utilization": cap.gpu_utilization,
        "total_gpus": cap.total_gpus,
        "available_gpus": cap.available_gpus,
        "telemetry_status": cap.telemetry_status,
    }


def _weigh_data(
    ranked: list[dict[str, Any]],
    data: DataPlacement,
    *,
    scale: float,
    missing: Callable[[dict[str, Any]], int],
) -> list[dict[str, Any]]:
    """Add the data term to capacity-ranked entries and rank them again.

    The term is ``data.weight`` times the Region's transfer cost relative to
    the costliest Region of ``ranked`` (0 for one that holds every input), in
    the ranking's units (``scale``). Each entry keeps its capacity score as
    ``capacity_score`` and reports its data numbers under ``data_locality``.
    The sort is stable, so Regions the term leaves tied keep their capacity
    order, and a Region missing more scored signals still ranks after one
    missing fewer, whatever its data.
    """
    relative = data.relative_costs([entry["region"] for entry in ranked])
    for entry in ranked:
        share = relative[entry["region"]]
        term = round(data.weight * share * scale, 4)
        entry["capacity_score"] = entry["score"]
        entry["score"] = round(entry["score"] + term, 4)
        entry["data_locality"] = data.region_record(entry["region"], share, term)
    return sorted(ranked, key=lambda entry: (missing(entry), entry["score"]))


def _add_data_reason(
    reasons: list[str], data: DataPlacement, best: str, capacity_pick: str
) -> None:
    """Lead the reasons with the data when it changed the pick; otherwise add it last."""
    phrase = data.reason(best, capacity_pick)
    if best == capacity_pick:
        reasons.append(phrase)
    else:
        reasons.insert(0, phrase)


def _instances_for_gpus(gpu_count: int, gpus_per_instance: int | None) -> int:
    """Whole instances that hold ``gpu_count`` GPUs, at least one.

    Spot Placement Score's ``TargetCapacity`` counts instances, not GPUs. When
    no GPU count is asked for or the type's GPU count is unknown in the Region,
    the score is asked for one instance.
    """
    if gpu_count <= 0 or not gpus_per_instance:
        return 1
    return math.ceil(gpu_count / gpus_per_instance)


def _check_backend(backend: str) -> None:
    if backend not in BACKENDS:
        raise ValueError(f"backend must be one of {', '.join(BACKENDS)}, not {backend!r}")


def _label_movement(ranking: dict[str, Any], check: MovementCheck) -> dict[str, Any]:
    """Put the data movement check's answers on a ranking."""
    reason = [ranking["reason"], check.summary()]
    if check.applied:
        for entry in ranking.get("all_regions", []):
            entry["data_movement"] = check.answer(entry["region"]).to_dict()
        picked = check.answer(ranking["region"])
        if picked.answer == UNKNOWN:
            reason.append(f"whether the data may move to {picked.region} is unknown")
    ranking["reason"] = ", ".join(reason)
    ranking["data_movement"] = check.to_dict()
    if check.refused():
        ranking["ineligible_regions"] = [
            *ranking.get("ineligible_regions", []),
            *check.refused(),
        ]
    return ranking


@dataclass
class RegionCapacity:
    """Capacity information for a region.

    ``queue_depth`` is the Region's SQS job queue backlog. ``running_jobs`` is
    the health monitor's ``ActiveJobs`` metric: Jobs in the job namespaces
    with a pending or running pod (the ``jobs`` signal).

    ``total_gpus`` and ``available_gpus`` are the health monitor's GPU counts:
    the GPUs the nodes report as allocatable, and those no running pod has
    requested. Both are None when the counts were not read (a monitor that
    predates them publishes none). They are not scored; ``total_gpus == 0``
    says the Region has no GPU nodes, so its 0% ``gpu_utilization`` is no
    idle GPU (see :attr:`without_gpu_nodes`).
    """

    region: str
    queue_depth: int = 0
    pending_jobs: int = 0
    running_jobs: int = 0
    gpu_utilization: float = 0.0
    cpu_utilization: float = 0.0
    available_gpus: int | None = None
    total_gpus: int | None = None
    avg_wait_time_seconds: int = 0
    recommendation_score: float = 0.0
    telemetry_status: str = "unknown"
    unavailable_signals: list[str] = field(default_factory=list)
    telemetry_errors: list[str] = field(default_factory=list)
    #: The Region's SageMaker HyperPod cluster, read only when the ``hyperpod``
    #: backend is asked for; ``None`` otherwise.
    hyperpod: HyperpodCapacity | None = None
    #: The Region's AWS PCS cluster, read only when the ``pcs`` backend is asked for.
    pcs: PcsCapacity | None = None

    @property
    def without_gpu_nodes(self) -> bool:
        """Whether the health monitor counted no allocatable GPU in the Region."""
        return self.total_gpus == 0


class MultiRegionCapacityChecker:
    """
    Checks capacity across multiple GCO regions.

    Provides:
    - Multi-region capacity overview
    - Intelligent region recommendation
    - Queue depth analysis
    - Resource utilization metrics
    """

    def __init__(self, config: GCOConfig | None = None):
        self.config = config or get_config()
        self._session = boto3.Session()
        # Errors from the most recent get_all_regions_capacity() sweep, so an
        # empty result can be distinguished as "checks failed" vs "no regions".
        self._last_region_errors: list[str] = []

    def _client(self, service: str, **kwargs: Any) -> Any:
        """A client for ``service`` from this checker's session, created under the lock."""
        with _CLIENT_LOCK:
            return self._session.client(service, **kwargs)

    @property
    def region_errors(self) -> list[str]:
        """The failures of the latest :meth:`get_all_regions_capacity` sweep.

        One ``"<region>: <error>"`` (or ``"region discovery: <error>"``) per
        failure, so a caller can tell "no deployed Regions" from "every check
        failed".
        """
        return list(self._last_region_errors)

    def get_region_capacity(self, region: str, *, backend: str = BACKEND_EKS) -> RegionCapacity:
        """Get capacity information while retaining telemetry uncertainty.

        ``backend`` ``hyperpod`` or ``pcs`` additionally reads that backend's
        capacity in the Region (:mod:`cli.capacity.backends`) onto the
        ``hyperpod`` / ``pcs`` field; the default ``eks`` reads nothing extra.
        """
        _check_backend(backend)
        from cli.aws_client import get_aws_client

        aws_client = get_aws_client(self.config)
        stack = aws_client.get_regional_stack(region)
        capacity = RegionCapacity(region=region)

        if not stack:
            capacity.telemetry_status = "unavailable"
            capacity.unavailable_signals = ["queue", "gpu", "cpu", "jobs"]
            capacity.telemetry_errors = ["Regional stack was not found"]
            capacity.recommendation_score = (
                len(_SCORED_TELEMETRY_SIGNALS) * _TELEMETRY_MISSING_SIGNAL_PENALTY
            )
            return capacity

        available = {"queue": False, "gpu": False, "cpu": False, "jobs": False}
        # The stack's outputs, kept for the backend reads below; ``None`` when
        # CloudFormation could not be asked.
        outputs: dict[str, str] | None = None

        # Get queue depth from SQS.
        try:
            cfn = self._client("cloudformation", region_name=region)
            response = cfn.describe_stacks(StackName=stack.stack_name)
            outputs = {
                output["OutputKey"]: output["OutputValue"]
                for output in response["Stacks"][0].get("Outputs", [])
            }

            queue_url = outputs.get("JobQueueUrl")
            if queue_url:
                sqs = self._client("sqs", region_name=region)
                # In-flight (not visible) messages are being applied right now
                # or waiting out a failed attempt; the processor deletes a
                # message once its manifests are applied, so they are not a
                # running-job count (that comes from ActiveJobs below).
                attrs = sqs.get_queue_attributes(
                    QueueUrl=queue_url,
                    AttributeNames=["ApproximateNumberOfMessages"],
                )["Attributes"]
                capacity.queue_depth = int(attrs.get("ApproximateNumberOfMessages", 0))
                available["queue"] = True
            else:
                capacity.telemetry_errors.append("Job queue URL was not present in stack outputs")
        except ClientError as e:
            logger.debug("Failed to get queue metrics for %s: %s", region, e)
            capacity.telemetry_errors.append(f"Queue telemetry failed: {e}")
        except Exception as e:
            logger.warning("Unexpected error getting queue metrics for %s: %s", region, e)
            capacity.telemetry_errors.append(f"Queue telemetry failed: {e}")

        # Query GPU and CPU independently so one failed metric does not erase
        # the other useful signal.
        try:
            cloudwatch = self._client("cloudwatch", region_name=region)
        except Exception as e:
            logger.warning("Failed to create CloudWatch client for %s: %s", region, e)
            capacity.telemetry_errors.append(f"CloudWatch telemetry failed: {e}")
        else:
            metric_specs = (
                ("gpu", "node_gpu_utilization", "gpu_utilization"),
                ("cpu", "node_cpu_utilization", "cpu_utilization"),
            )
            for signal, metric_name, attribute in metric_specs:
                try:
                    response = cloudwatch.get_metric_statistics(
                        Namespace="ContainerInsights",
                        MetricName=metric_name,
                        Dimensions=[{"Name": "ClusterName", "Value": stack.cluster_name}],
                        StartTime=datetime.now(UTC) - timedelta(minutes=5),
                        EndTime=datetime.now(UTC),
                        Period=300,
                        Statistics=["Average"],
                    )
                    datapoints = response.get("Datapoints", [])
                    allocation = (
                        None
                        if datapoints or signal != "gpu"
                        else self._gpu_allocation(cloudwatch, stack.cluster_name, region)
                    )
                    if datapoints:
                        # CloudWatch returns datapoints unordered; read the
                        # newest, as the running-job reading below does.
                        newest = max(
                            datapoints,
                            key=lambda point: point.get("Timestamp") or _OLDEST_TIMESTAMP,
                        )
                        setattr(capacity, attribute, newest["Average"])
                        available[signal] = True
                    elif allocation is not None:
                        capacity.gpu_utilization = allocation
                        available[signal] = True
                    else:
                        capacity.telemetry_errors.append(
                            f"{signal.upper()} telemetry returned no datapoints"
                        )
                except ClientError as e:
                    logger.debug("Failed to get %s metrics for %s: %s", signal, region, e)
                    capacity.telemetry_errors.append(f"{signal.upper()} telemetry failed: {e}")
                except Exception as e:
                    logger.warning(
                        "Unexpected error getting %s metrics for %s: %s", signal, region, e
                    )
                    capacity.telemetry_errors.append(f"{signal.upper()} telemetry failed: {e}")

            try:
                end = datetime.now(UTC)
                response = cloudwatch.get_metric_statistics(
                    Namespace=_ACTIVE_JOBS_NAMESPACE,
                    MetricName=_ACTIVE_JOBS_METRIC,
                    Dimensions=[
                        {"Name": "ClusterName", "Value": stack.cluster_name},
                        {"Name": "Region", "Value": region},
                    ],
                    StartTime=end - timedelta(minutes=5),
                    EndTime=end,
                    Period=60,
                    Statistics=["Maximum"],
                )
                datapoints = response.get("Datapoints", [])
                if datapoints:
                    newest = max(datapoints, key=lambda point: point["Timestamp"])
                    capacity.running_jobs = round(newest["Maximum"])
                    available["jobs"] = True
                else:
                    capacity.telemetry_errors.append("Running-job telemetry returned no datapoints")
            except ClientError as e:
                logger.debug("Failed to get running-job metrics for %s: %s", region, e)
                capacity.telemetry_errors.append(f"Running-job telemetry failed: {e}")
            except Exception as e:
                logger.warning("Unexpected error getting running-job metrics for %s: %s", region, e)
                capacity.telemetry_errors.append(f"Running-job telemetry failed: {e}")

            counts = self._gpu_counts(cloudwatch, stack.cluster_name, region)
            if counts is not None:
                allocatable, requested = counts
                capacity.total_gpus = allocatable
                capacity.available_gpus = max(allocatable - requested, 0)

        capacity.unavailable_signals = [
            signal for signal, is_available in available.items() if not is_available
        ]
        if not capacity.unavailable_signals:
            capacity.telemetry_status = "complete"
        elif len(capacity.unavailable_signals) == len(available):
            capacity.telemetry_status = "unavailable"
        else:
            capacity.telemetry_status = "partial"

        base_score = (
            capacity.queue_depth * 10 + capacity.gpu_utilization + capacity.running_jobs * 5
        )
        missing_scored_signals = _SCORED_TELEMETRY_SIGNALS.intersection(
            capacity.unavailable_signals
        )
        capacity.recommendation_score = base_score + (
            len(missing_scored_signals) * _TELEMETRY_MISSING_SIGNAL_PENALTY
        )

        if backend == BACKEND_HYPERPOD:
            capacity.hyperpod = hyperpod_capacity(
                region,
                outputs,
                client_factory=self._session.client,
                gpus_per_instance=self._ml_gpu_lookup(region),
            )
        elif backend == BACKEND_PCS:
            capacity.pcs = pcs_capacity(
                region,
                outputs,
                client_factory=self._session.client,
                slurm_status=lambda: aws_client.call_api(
                    "GET", _SLURM_STATUS_PATH, region=region, params={"backend": BACKEND_PCS}
                ),
                slurm_nodes=lambda: aws_client.call_api(
                    "GET", _SLURM_NODES_PATH, region=region, params={"backend": BACKEND_PCS}
                ),
            )
        return capacity

    @staticmethod
    def _gpu_allocation(cloudwatch: Any, cluster_name: str, region: str) -> float | None:
        """The health monitor's newest GPU allocation share for the cluster, or None."""
        end = datetime.now(UTC)
        response = cloudwatch.get_metric_statistics(
            Namespace=_ACTIVE_JOBS_NAMESPACE,
            MetricName=_GPU_ALLOCATION_METRIC,
            Dimensions=[
                {"Name": "ClusterName", "Value": cluster_name},
                {"Name": "Region", "Value": region},
            ],
            StartTime=end - timedelta(minutes=5),
            EndTime=end,
            Period=60,
            Statistics=["Average"],
        )
        datapoints = response.get("Datapoints", [])
        if not datapoints:
            return None
        newest = max(datapoints, key=lambda point: point.get("Timestamp") or _OLDEST_TIMESTAMP)
        return float(newest["Average"])

    @staticmethod
    def _gpu_counts(cloudwatch: Any, cluster_name: str, region: str) -> tuple[int, int] | None:
        """The health monitor's newest ``(allocatable, requested)`` GPU counts, or None.

        None when either series has no datapoint in the last five minutes (a
        monitor that predates the counts publishes neither) or a read fails.
        The counts are not a scored signal, so a missing one leaves the
        telemetry status and errors alone.
        """
        end = datetime.now(UTC)
        counts: list[int] = []
        for metric_name in (_GPU_ALLOCATABLE_METRIC, _GPU_REQUESTED_METRIC):
            try:
                response = cloudwatch.get_metric_statistics(
                    Namespace=_ACTIVE_JOBS_NAMESPACE,
                    MetricName=metric_name,
                    Dimensions=[
                        {"Name": "ClusterName", "Value": cluster_name},
                        {"Name": "Region", "Value": region},
                    ],
                    StartTime=end - timedelta(minutes=5),
                    EndTime=end,
                    Period=60,
                    Statistics=["Maximum"],
                )
                datapoints = response.get("Datapoints", [])
                if not datapoints:
                    return None
                newest = max(
                    datapoints, key=lambda point: point.get("Timestamp") or _OLDEST_TIMESTAMP
                )
                counts.append(max(round(newest["Maximum"]), 0))
            except Exception as e:
                logger.debug("Failed to get %s for %s: %s", metric_name, region, e)
                return None
        return counts[0], counts[1]

    def _ml_gpu_lookup(self, region: str) -> Callable[[str], int | None]:
        """GPUs per node of an ``ml.*`` type, from EC2's description of its EC2 twin.

        One EC2 call per distinct type and Region; ``None`` when EC2 does not
        describe the type there (the HyperPod ranking then treats the group's
        GPU count as unknown rather than as zero).
        """
        checker = CapacityChecker(self.config)
        cache: dict[str, int | None] = {}

        def lookup(instance_type: str) -> int | None:
            if instance_type not in cache:
                info = checker.get_instance_info(ec2_equivalent(instance_type), region=region)
                cache[instance_type] = info.gpu_count if info else None
            return cache[instance_type]

        return lookup

    def get_all_regions_capacity(self, *, backend: str = BACKEND_EKS) -> list[RegionCapacity]:
        """Get capacity information for all deployed regions."""
        _check_backend(backend)
        from cli.aws_client import get_aws_client

        self._last_region_errors = []
        try:
            aws_client = get_aws_client(self.config)
            stacks = aws_client.discover_regional_stacks()
        except Exception as e:
            logger.warning("Failed to discover regional stacks: %s", e)
            self._last_region_errors.append(f"region discovery: {e}")
            return []

        capacities = []
        for region in stacks:
            try:
                capacity = self.get_region_capacity(region, backend=backend)
                capacities.append(capacity)
            except Exception as e:
                logger.warning("Failed to get capacity for region %s: %s", region, e)
                self._last_region_errors.append(f"{region}: {e}")
                continue

        return capacities

    def recommend_region_for_job(
        self,
        gpu_required: bool = False,
        min_gpus: int = 0,
        instance_type: str | None = None,
        gpu_count: int = 0,
        *,
        backend: str = BACKEND_EKS,
        data: Sequence[DataInput] | None = None,
        data_weight: float = DEFAULT_DATA_WEIGHT,
    ) -> dict[str, Any]:
        """
        Recommend the optimal region for job placement.

        When instance_type is provided, uses weighted multi-signal scoring that
        combines spot placement scores, pricing, queue depth, GPU utilization,
        and running job counts. Falls back to simple scoring when instance_type
        is not specified.

        ``backend`` ``hyperpod`` or ``pcs`` ranks only the Regions where that
        backend is deployed, on the backend's own capacity (see
        :meth:`_hyperpod_recommend` and :meth:`_pcs_recommend`), and raises
        :class:`NoEligibleRegionError` when no Region qualifies instead of
        falling back to the default Region, where the work could not run.

        ``data`` names the job's input data (:mod:`cli.capacity.data_locality`).
        The EKS rankings then add a data term to each Region's score:
        ``data_weight`` times what the Region would pay to pull the inputs,
        relative to the costliest candidate (see :func:`_weigh_data`). The
        ``hyperpod`` and ``pcs`` rankings keep their order and only report the
        numbers. Every case reports them under ``data_locality``; without
        ``data`` the result is what it was before data was weighed.

        With the cdk.json ``data_movement_check`` enabled
        (:mod:`cli.capacity.data_movement`), the Regions the input data may not
        move to are left out and listed under ``ineligible_regions``, and
        :class:`NoEligibleRegionError` is raised when that leaves none, the
        default-Region fallback included; it also says which Regions' capacity
        could not be read. Regions whose answer is unknown are
        ranked and labelled: each entry of ``all_regions`` carries
        ``data_movement``, as does the result, and ``reason`` says when the
        Region picked is unknown.

        Args:
            gpu_required: Whether the job requires GPUs
            min_gpus: Minimum number of GPUs required
            instance_type: Specific instance type for workload-aware scoring
            gpu_count: Number of GPUs required
            backend: ``eks`` (default), ``hyperpod`` or ``pcs``
            data: The job's inputs, from
                :func:`cli.capacity.data_locality.resolve_data_inputs`
            data_weight: How much the data term counts against capacity, 0 or
                more; 0 reports the numbers without changing the order

        Returns:
            Dictionary with recommended region and justification
        """
        _check_backend(backend)
        if data_weight < 0:
            raise ValueError(f"data_weight must be 0 or more, not {data_weight}")
        requirements: dict[str, Any] = {
            "min_gpus": min_gpus,
            "instance_type": instance_type,
            "gpu_count": gpu_count,
            "backend": backend,
            "data": data,
            "data_weight": data_weight,
        }
        movement_policy = load_movement_policy()
        if movement_policy is None:
            return self._rank_regions(None, **requirements)

        check = movement_policy.check(
            data,
            config=self.config,
            client_factory=lambda region: self._client("s3", region_name=region),
        )
        try:
            ranking = self._rank_regions(check, **requirements)
        except NoEligibleRegionError as exc:
            if not check.refused():
                raise
            message = str(exc)
            refused = [entry for entry in check.refused() if entry not in exc.ineligible]
            if refused:
                message += (
                    f". Left out by the data movement check ({check.source}): "
                    f"{check.describe_refused()}"
                )
            # A Region whose capacity could not be read is not a candidate at all:
            # say so, or the refusal reads as the only reason.
            read_errors = self.region_errors
            unsaid = [error for error in read_errors if error not in message]
            if unsaid:
                message += f". Capacity could not be read: {'; '.join(unsaid)}"
            raise NoEligibleRegionError(message, [*exc.ineligible, *refused], read_errors) from exc
        return _label_movement(ranking, check)

    def _allowed_capacities(
        self, check: MovementCheck | None, *, backend: str = BACKEND_EKS
    ) -> list[RegionCapacity]:
        """Each Region's capacity, without the Regions the input data may not move to."""
        capacities = (
            self.get_all_regions_capacity()
            if backend == BACKEND_EKS
            else self.get_all_regions_capacity(backend=backend)
        )
        if check is None:
            return capacities
        kept = check.candidates([cap.region for cap in capacities])
        return [cap for cap in capacities if cap.region in kept]

    def _rank_regions(
        self,
        check: MovementCheck | None,
        *,
        min_gpus: int,
        instance_type: str | None,
        gpu_count: int,
        backend: str,
        data: Sequence[DataInput] | None,
        data_weight: float,
    ) -> dict[str, Any]:
        """The ranking itself, over the Regions ``check`` keeps."""
        if backend == BACKEND_HYPERPOD:
            ranking = self._hyperpod_recommend(
                self._allowed_capacities(check, backend=backend),
                gpus_required=gpu_count or min_gpus,
                instance_type=instance_type,
            )
            return self._attach_data(ranking, data, data_weight, backend) if data else ranking
        if backend == BACKEND_PCS:
            ranking = self._pcs_recommend(
                self._allowed_capacities(check, backend=backend),
                instance_type=instance_type,
                gpu_count=gpu_count or min_gpus,
            )
            return self._attach_data(ranking, data, data_weight, backend) if data else ranking

        capacities = self._allowed_capacities(check)
        placement = (
            self._data_placement(data, [cap.region for cap in capacities], data_weight)
            if data
            else None
        )

        if not capacities:
            if check is not None:
                # The fallback names the default Region: never one the data may not move to.
                check.candidates([self.config.default_region])
            fallback = self._no_capacity_fallback()
            if placement is not None:
                fallback["data_locality"] = placement.summary([], capacity_pick=None, weighed=False)
            return fallback

        # If every region lacks cluster telemetry, prefer the configured
        # default as a deterministic fallback rather than treating zero-valued
        # failed measurements as evidence of ideal capacity.
        if all(cap.telemetry_status == "unavailable" for cap in capacities):
            capacities = sorted(
                capacities,
                key=lambda cap: (
                    cap.region != self.config.default_region,
                    cap.recommendation_score,
                ),
            )

        # When instance_type is provided, use weighted scoring with capacity data
        if instance_type:
            return self._weighted_recommend(
                capacities, instance_type, gpu_count or min_gpus, data=placement
            )

        # Fallback: simple scoring (existing behavior)
        return self._simple_recommend(capacities, data=placement)

    def _no_capacity_fallback(self) -> dict[str, Any]:
        """The default Region, when no Region's capacity could be read."""
        conservative_score = len(_SCORED_TELEMETRY_SIGNALS) * _TELEMETRY_MISSING_SIGNAL_PENALTY
        if self._last_region_errors:
            # The emptiness is due to underlying AWS failures, not an absence
            # of configured regions — surface the real error instead of a
            # benign "no capacity" message that masks it.
            details = "; ".join(self._last_region_errors)
            return {
                "region": self.config.default_region,
                "reason": f"Capacity checks failed for all regions: {details}",
                "score": conservative_score,
                "error": details,
                "telemetry_status": "unavailable",
            }
        return {
            "region": self.config.default_region,
            "reason": "No capacity data available, using default region",
            "score": conservative_score,
            "telemetry_status": "unavailable",
        }

    def _data_placement(
        self, data: Sequence[DataInput], regions: Iterable[str], weight: float
    ) -> DataPlacement:
        """What each of ``regions`` would move of ``data``, priced from the AWS Price List."""
        prices = TransferPriceList(lambda: self._client("pricing", region_name=PRICE_LIST_REGION))
        return plan_data_placement(data, regions, weight=weight, prices=prices)

    def _attach_data(
        self, ranking: dict[str, Any], data: Sequence[DataInput], weight: float, backend: str
    ) -> dict[str, Any]:
        """Report the data numbers on a backend's ranking, whose order they leave alone."""
        entries: list[dict[str, Any]] = ranking["all_regions"]
        regions = [entry["region"] for entry in entries]
        placement = self._data_placement(data, regions, weight)
        relative = placement.relative_costs(regions)
        for entry in entries:
            entry["data_locality"] = placement.region_record(
                entry["region"], relative[entry["region"]], 0.0
            )
        best = ranking["region"]
        ranking["reason"] = f"{ranking['reason']}, {placement.reason(best, best)}"
        summary = placement.summary(regions, capacity_pick=best, weighed=False)
        summary["notes"].append(
            f"The {backend} ranking does not weigh input data: the numbers are for reference "
            "and the order is the ranking's own"
        )
        ranking["data_locality"] = summary
        return ranking

    def _simple_recommend(
        self, capacities: list[RegionCapacity], *, data: DataPlacement | None = None
    ) -> dict[str, Any]:
        """Recommend observed capacity before comparing numeric load scores.

        With ``data``, the data term (in load points, see
        :data:`SIMPLE_POINTS_PER_WEIGHT`) joins each Region's score.
        """
        all_unavailable = all(cap.telemetry_status == "unavailable" for cap in capacities)
        sorted_capacities = sorted(
            capacities,
            key=lambda cap: (
                cap.region != self.config.default_region if all_unavailable else False,
                _missing_scored_signal_count(cap),
                cap.recommendation_score,
                cap.region,
            ),
        )
        capacity_pick = sorted_capacities[0].region
        ranked = [_simple_entry(cap) for cap in sorted_capacities]
        if data is not None:
            missing = {cap.region: _missing_scored_signal_count(cap) for cap in capacities}
            ranked = _weigh_data(
                ranked,
                data,
                scale=SIMPLE_POINTS_PER_WEIGHT,
                missing=lambda entry: missing[entry["region"]],
            )
            by_region = {cap.region: cap for cap in capacities}
            sorted_capacities = [by_region[entry["region"]] for entry in ranked]
        best = sorted_capacities[0]

        reasons = []
        if best.telemetry_errors:
            if best.telemetry_status == "unavailable":
                reasons.append("capacity telemetry unavailable; using conservative fallback")
            else:
                reasons.append("capacity telemetry is partial")

        if "queue" not in best.unavailable_signals:
            if best.queue_depth == 0:
                reasons.append("empty queue")
            elif best.queue_depth < 5:
                reasons.append(f"low queue depth ({best.queue_depth})")

        if "gpu" not in best.unavailable_signals:
            if best.without_gpu_nodes:
                reasons.append(NO_GPU_NODES_REASON)
            elif best.gpu_utilization < 50:
                reasons.append(f"{100 - best.gpu_utilization:.0f}% GPU available")
            elif best.gpu_utilization < 80:
                reasons.append(f"moderate GPU utilization ({best.gpu_utilization:.0f}%)")

        if "jobs" not in best.unavailable_signals:
            if best.running_jobs == 0:
                reasons.append("no running jobs")
            elif best.running_jobs < 5:
                reasons.append(f"few running jobs ({best.running_jobs})")

        if data is not None:
            _add_data_reason(reasons, data, best.region, capacity_pick)

        reason = ", ".join(reasons) if reasons else "best overall capacity"

        result = {
            "region": best.region,
            "reason": reason,
            "score": ranked[0]["score"],
            "queue_depth": best.queue_depth,
            "gpu_utilization": best.gpu_utilization,
            "total_gpus": best.total_gpus,
            "available_gpus": best.available_gpus,
            "running_jobs": best.running_jobs,
            "telemetry_status": best.telemetry_status,
            "telemetry_errors": best.telemetry_errors or None,
            "all_regions": ranked,
        }
        if data is not None:
            result["data_locality"] = data.summary(
                [entry["region"] for entry in ranked], capacity_pick=capacity_pick, weighed=True
            )
        return result

    def _weighted_recommend(  # noqa: C901 - predates the complexity limit
        self,
        capacities: list[RegionCapacity],
        instance_type: str,
        gpu_count: int = 0,
        *,
        data: DataPlacement | None = None,
    ) -> dict[str, Any]:
        """
        Workload-aware recommendation using weighted multi-signal scoring.

        Gathers per-region capacity data for the specific instance type and
        combines it with cluster metrics using weighted scoring. A Region that
        does not offer the type is left out (``ineligible_regions``); one whose
        offering could not be checked stays in with a missing signal, so it
        ranks after the Regions confirmed to sell the type. With ``data``, the
        data term joins each offering Region's score on the same 0-1 scale.

        Raises:
            NoEligibleRegionError: no Region offers the type.
        """
        instance_type, _alias_note = blocks.normalize_instance_type(instance_type)
        capacity_checker = CapacityChecker(self.config)

        scored_regions: list[dict[str, Any]] = []
        ineligible: list[dict[str, str]] = []

        for cap in capacities:
            region = cap.region
            telemetry_errors = list(cap.telemetry_errors)

            # A Region that does not sell the type cannot run the work, however
            # idle it is; its instance signals would just read as zeros.
            offered: bool | None = None
            try:
                offered = capacity_checker.check_instance_available_in_region(instance_type, region)
            except CapacityCheckError as e:
                telemetry_errors.append(str(e))
            if offered is False:
                ineligible.append(
                    {"region": region, "reason": f"{instance_type} is not offered in {region}"}
                )
                continue

            # Gather instance-specific signals for this region
            spot_score = 0.0
            spot_price_ratio = 1.0  # spot/on-demand ratio (lower = better savings)
            spot_target_instances = 1

            try:
                spot_target_instances = _instances_for_gpus(
                    gpu_count, capacity_checker.gpus_per_instance(instance_type, region)
                )
                placement_scores = capacity_checker.get_spot_placement_score(
                    instance_type, region, target_capacity=spot_target_instances
                )
                if placement_scores:
                    spot_score = placement_scores.get("regional", 0) / 10.0  # Normalize to 0-1
            except Exception as e:
                logger.debug(
                    "Failed to get spot placement score for %s in %s: %s",
                    sanitize_log_value(instance_type),
                    region,
                    e,
                )

            try:
                spot_prices = capacity_checker.get_spot_price_history(instance_type, region)
                on_demand_price = capacity_checker.get_on_demand_price(instance_type, region)

                if spot_prices and on_demand_price and on_demand_price > 0:
                    avg_spot = statistics.mean(sp.current_price for sp in spot_prices)
                    spot_price_ratio = avg_spot / on_demand_price
            except Exception as e:
                logger.debug(
                    "Failed to get spot pricing for %s in %s: %s",
                    sanitize_log_value(instance_type),
                    region,
                    e,
                )

            # Capacity Block trend — compares near-term vs far-term offering
            # density to detect whether AWS is adding or consuming capacity
            # in this region for the requested instance type.
            try:
                cb_trend = capacity_checker.get_capacity_block_trend(instance_type, region)
            except Exception:
                cb_trend = 0.0

            weighted_score = compute_weighted_score(
                spot_placement_score=spot_score,
                spot_price_ratio=spot_price_ratio,
                queue_depth=cap.queue_depth,
                gpu_utilization=cap.gpu_utilization,
                running_jobs=cap.running_jobs,
                capacity_block_trend=cb_trend,
            )
            missing_scored_signals = _missing_scored_signal_count(cap) + (offered is None)

            scored_regions.append(
                {
                    "region": region,
                    "offered": offered,
                    "score": weighted_score,
                    "queue_depth": cap.queue_depth,
                    "gpu_utilization": cap.gpu_utilization,
                    "total_gpus": cap.total_gpus,
                    "available_gpus": cap.available_gpus,
                    "running_jobs": cap.running_jobs,
                    "spot_placement_score": spot_score,
                    "spot_target_instances": spot_target_instances,
                    "spot_price_ratio": spot_price_ratio,
                    "capacity_block_trend": cb_trend,
                    "telemetry_status": cap.telemetry_status,
                    "telemetry_errors": telemetry_errors or None,
                    "unavailable_scored_signals": missing_scored_signals,
                }
            )

        if not scored_regions:
            details = "; ".join(entry["reason"] for entry in ineligible)
            raise NoEligibleRegionError(
                f"No deployed Region offers {instance_type} ({details}). Check the type "
                "with 'gco capacity instance-info', or deploy a Region that offers it",
                ineligible,
            )

        scored_regions.sort(
            key=lambda item: (
                item["unavailable_scored_signals"],
                item["score"],
                item["region"],
            )
        )
        capacity_pick = scored_regions[0]["region"]
        if data is not None:
            scored_regions = _weigh_data(
                scored_regions,
                data,
                scale=1.0,
                missing=lambda item: item["unavailable_scored_signals"],
            )
        best = scored_regions[0]

        # Build justification from the signals
        reasons = []
        if best.get("telemetry_errors"):
            if best["telemetry_status"] == "unavailable":
                reasons.append("cluster telemetry unavailable")
            else:
                reasons.append("cluster telemetry is partial")

        if best["spot_placement_score"] >= 0.7:
            reasons.append(f"high spot availability ({best['spot_placement_score']:.0%})")
        elif best["spot_placement_score"] >= 0.4:
            reasons.append(f"moderate spot availability ({best['spot_placement_score']:.0%})")

        if best["spot_price_ratio"] < 0.5:
            reasons.append(f"good spot savings ({1 - best['spot_price_ratio']:.0%} off on-demand)")

        if "queue" not in next(
            cap.unavailable_signals for cap in capacities if cap.region == best["region"]
        ):
            if best["queue_depth"] == 0:
                reasons.append("empty queue")
            elif best["queue_depth"] < 5:
                reasons.append(f"low queue depth ({best['queue_depth']})")

        if "gpu" not in next(
            cap.unavailable_signals for cap in capacities if cap.region == best["region"]
        ):
            if best["total_gpus"] == 0:
                reasons.append(NO_GPU_NODES_REASON)
            elif best["gpu_utilization"] < 50:
                reasons.append(f"{100 - best['gpu_utilization']:.0f}% GPU available")

        if "jobs" not in next(
            cap.unavailable_signals for cap in capacities if cap.region == best["region"]
        ):
            if best["running_jobs"] == 0:
                reasons.append("no running jobs")
            elif best["running_jobs"] < 5:
                reasons.append(f"few running jobs ({best['running_jobs']})")

        if best.get("capacity_block_trend", 0) > 0.2:
            reasons.append("capacity block availability trending up")
        elif best.get("capacity_block_trend", 0) < -0.2:
            reasons.append("capacity block availability trending down")

        if data is not None:
            _add_data_reason(reasons, data, best["region"], capacity_pick)

        reason = ", ".join(reasons) if reasons else f"best weighted score for {instance_type}"

        result = {
            "region": best["region"],
            "reason": reason,
            "score": best["score"],
            "queue_depth": best["queue_depth"],
            "gpu_utilization": best["gpu_utilization"],
            "total_gpus": best["total_gpus"],
            "available_gpus": best["available_gpus"],
            "running_jobs": best["running_jobs"],
            "instance_type": instance_type,
            "scoring_method": "weighted",
            "telemetry_status": best["telemetry_status"],
            "telemetry_errors": best["telemetry_errors"],
            "all_regions": scored_regions,
            "ineligible_regions": ineligible,
        }
        if data is not None:
            result["data_locality"] = data.summary(
                [item["region"] for item in scored_regions],
                capacity_pick=capacity_pick,
                weighed=True,
            )
        return result

    def _no_eligible_region(
        self,
        backend_label: str,
        ineligible: list[dict[str, str]],
        cdk_key: str,
        shape_ineligible: bool = False,
    ) -> NoEligibleRegionError:
        """The error for a backend ranking that found no Region to place on."""
        if shape_ineligible:
            details = [f"{entry['region']}: {entry['reason']}" for entry in ineligible]
            details.extend(self._last_region_errors)
            return NoEligibleRegionError(
                f"No Region has an AWS PCS node group that can run the requested shape "
                f"({'; '.join(details)}). Choose a different --instance-type or --gpu-count, "
                f"or add a matching compute node group",
                ineligible,
            )
        details = [f"{entry['region']}: {entry['reason']}" for entry in ineligible]
        details.extend(self._last_region_errors)
        if not details:
            details.append("no regional stack was found")
        return NoEligibleRegionError(
            f"No deployed Region runs {backend_label} ({'; '.join(details)}). Turn on "
            f"{cdk_key} in cdk.json for a Region and deploy it, or choose a Region with --region",
            ineligible,
        )

    def _queue_reasons(self, cap: RegionCapacity) -> list[str]:
        """The shared job-queue and running-job notes the backend rankings reuse."""
        reasons = []
        if "queue" in cap.unavailable_signals:
            reasons.append("job queue telemetry unavailable")
        elif cap.queue_depth == 0:
            reasons.append("empty queue")
        elif cap.queue_depth < 5:
            reasons.append(f"low queue depth ({cap.queue_depth})")
        if "jobs" not in cap.unavailable_signals:
            if cap.running_jobs == 0:
                reasons.append("no running jobs")
            elif cap.running_jobs < 5:
                reasons.append(f"few running jobs ({cap.running_jobs})")
        return reasons

    def _hyperpod_recommend(
        self,
        capacities: list[RegionCapacity],
        *,
        gpus_required: int = 0,
        instance_type: str | None = None,
    ) -> dict[str, Any]:
        """Rank the Regions whose regional stack publishes a SageMaker HyperPod cluster.

        Lower scores win. A Region scores 1000 for each of: a cluster that is
        not ``InService`` with every instance group at its target count, a
        GPU pool known to be smaller than ``gpus_required``, an undescribable
        cluster, and a missing job-queue signal; then ``queue_depth x 10 +
        running_jobs x 5`` for the Region's shared job queue, which HyperPod
        work waits in like any other. Ties go to the larger HyperPod GPU pool,
        then the more nodes, then the Region name. With ``instance_type``,
        only Regions whose cluster has an instance group of that type (either
        spelling, ``ml.g5.8xlarge`` or ``g5.8xlarge``) qualify, and the pool
        is that group's GPUs.

        Busy GPUs on HyperPod nodes are not visible from outside the cluster,
        so a healthy cluster with a large pool and an empty Region queue is
        the best this ranking can tell apart.
        """
        wanted = ml_instance_type(instance_type) if instance_type else None
        eligible: list[tuple[tuple[float, int, int, str], dict[str, Any]]] = []
        ineligible: list[dict[str, str]] = []
        for cap in capacities:
            hp = cap.hyperpod
            if hp is None or not hp.deployed:
                reason = hp.errors[0] if hp and hp.errors else "SageMaker HyperPod is not deployed"
                ineligible.append({"region": cap.region, "reason": reason})
                continue
            gpus: int | None = None
            if "cluster" not in hp.unavailable_signals:
                groups = hp.instance_groups
                if wanted:
                    groups = [group for group in groups if group.instance_type == wanted]
                    if not groups:
                        ineligible.append(
                            {
                                "region": cap.region,
                                "reason": f"no HyperPod instance group of {wanted}",
                            }
                        )
                        continue
                gpus = sum_gpus(groups)
            fits = None if gpus is None or gpus_required <= 0 else gpus >= gpus_required
            penalty = 0.0
            if not hp.healthy:
                penalty += _TELEMETRY_MISSING_SIGNAL_PENALTY
            if fits is False:
                penalty += _TELEMETRY_MISSING_SIGNAL_PENALTY
            missing = set(hp.unavailable_signals)
            missing.update({"queue", "jobs"}.intersection(cap.unavailable_signals))
            score = (
                penalty
                + len(missing) * _TELEMETRY_MISSING_SIGNAL_PENALTY
                + cap.queue_depth * 10
                + cap.running_jobs * 5
            )
            entry = {
                "region": cap.region,
                "score": score,
                "queue_depth": cap.queue_depth,
                "running_jobs": cap.running_jobs,
                "gpu_utilization": cap.gpu_utilization,
                "telemetry_status": cap.telemetry_status,
                "telemetry_errors": (cap.telemetry_errors + hp.errors) or None,
                "unavailable_scored_signals": len(missing),
                "healthy": hp.healthy,
                "gpus_available": gpus,
                "fits": fits,
                "hyperpod": asdict(hp),
            }
            eligible.append(((score, -(gpus or 0), -hp.nodes_current, cap.region), entry))

        if not eligible:
            raise self._no_eligible_region("SageMaker HyperPod", ineligible, "hyperpod")

        eligible.sort(key=lambda item: item[0])
        ranked = [entry for _key, entry in eligible]
        best = ranked[0]
        best_cap = next(cap for cap in capacities if cap.region == best["region"])
        hp = best_cap.hyperpod
        assert hp is not None  # nosec B101  # eligible entries all carry a cluster

        reasons = []
        if "cluster" in hp.unavailable_signals:
            reasons.append("HyperPod cluster could not be described")
        elif hp.healthy:
            reasons.append(
                f"HyperPod cluster InService ({hp.nodes_current} of {hp.nodes_target} nodes"
                + (
                    f", {best['gpus_available']} GPUs)"
                    if best["gpus_available"] is not None
                    else ")"
                )
            )
        else:
            reasons.append(
                f"HyperPod cluster {hp.status or 'in an unknown state'} "
                f"({hp.nodes_current} of {hp.nodes_target} nodes)"
            )
        if best["fits"] is True:
            reasons.append(f"fits the {gpus_required} GPUs requested")
        elif best["fits"] is False:
            reasons.append(
                f"cannot fit the {gpus_required} GPUs requested "
                f"({best['gpus_available']} on HyperPod nodes)"
            )
        elif gpus_required > 0:
            reasons.append("GPU count of its HyperPod nodes is unknown")
        reasons.extend(self._queue_reasons(best_cap))

        return {
            "region": best["region"],
            "reason": ", ".join(reasons),
            "score": best["score"],
            "backend": BACKEND_HYPERPOD,
            "scoring_method": "hyperpod",
            "gpus_required": gpus_required,
            "instance_type": wanted,
            "queue_depth": best["queue_depth"],
            "running_jobs": best["running_jobs"],
            "gpu_utilization": best["gpu_utilization"],
            "telemetry_status": best["telemetry_status"],
            "telemetry_errors": best["telemetry_errors"],
            "hyperpod": best["hyperpod"],
            "all_regions": ranked,
            "ineligible_regions": ineligible,
        }

    def _pcs_shape(
        self, cap: RegionCapacity, pcs: PcsCapacity, instance_type: str | None, gpu_count: int
    ) -> dict[str, Any] | None:
        """The headroom of the node groups that can launch the asked-for shape.

        A group matches when it lists ``instance_type`` (when given) and, for a
        ``gpu_count``, an instance type with GPUs (EC2's count, looked up once per
        type). ``required_instances`` is ``gpu_count`` over the smallest matching
        type's GPUs, at least one. ``matching_headroom`` is ``None`` when a
        matching group's maximum or a matching type's GPU count is unknown.
        Returns ``None`` when no group matches.
        """
        wanted = blocks.normalize_instance_type(instance_type)[0].lower() if instance_type else None
        lookup = self._ml_gpu_lookup(cap.region) if gpu_count > 0 else None
        names: list[str] = []
        room: list[int | None] = []
        gpus_per_instance: list[tuple[int, int | None]] = []
        unknown_gpus = False
        for group in pcs.node_groups:
            types = [t for t in group.instance_types if wanted is None or t.lower() == wanted]
            if lookup is not None:
                counts = {t: lookup(t) for t in types}
                unknown_gpus = unknown_gpus or None in counts.values()
                types = [t for t, n in counts.items() if n is None or n > 0]
                gpus_per_instance.extend(
                    (n, group.headroom) for t, n in counts.items() if t in types and n
                )
            if types:
                names.append(group.name or group.id)
                room.append(group.headroom)
        if not names:
            return None
        known = None not in room and not unknown_gpus
        required = 1
        if gpu_count > 0 and gpus_per_instance:
            # Groups with no room left cannot serve the request, so they do not set
            # the size unless every matching group is full (then stay conservative).
            usable = [n for n, room_left in gpus_per_instance if room_left != 0]
            required = math.ceil(gpu_count / min(usable or [n for n, _ in gpus_per_instance]))
        return {
            "matching_node_groups": names,
            "matching_headroom": sum(r for r in room if r is not None) if known else None,
            "required_instances": required,
        }

    def _pcs_recommend(
        self,
        capacities: list[RegionCapacity],
        *,
        instance_type: str | None = None,
        gpu_count: int = 0,
    ) -> dict[str, Any]:
        """Rank the Regions whose regional stack publishes an AWS PCS cluster.

        Lower scores win. A Region scores 1000 for each of: a cluster that is
        not ``ACTIVE``, and each source that could not be read (the cluster,
        its node groups and their instances, Slurm through the regional API);
        500 when its compute node groups are at their maximum with no idle
        Slurm node, so new work would wait; then ``pending Slurm jobs x 10 +
        running Slurm jobs x 5``; then the EC2 launch outlook of the nodes it
        would launch (:mod:`cli.capacity.launch_outlook`): 250 when poor, 100
        when fair, nothing when good or unknown. A poor outlook so weighs as
        much as 25 pending jobs and stays below the 500 and 1000 penalties. A
        Region with an idle Slurm node needs no launch, and its outlook is
        not read. Ties go to the larger headroom (instances the ``ACTIVE``
        node groups may still launch), then more idle nodes, then the Region
        name. The Region's EKS job queue plays no part: Slurm work never goes
        through it.

        With ``instance_type`` or ``gpu_count`` the ranking is shape-aware: only
        the node groups that can launch the shape count (see :meth:`_pcs_shape`).
        A Region whose node groups were read and none matches is not eligible.
        The 500 applies when the matching groups cannot launch the instances the
        shape needs (idle nodes are not tied to a group, so they do not lift it),
        an unknown matching headroom scores 1000 unless the node groups were
        already unreadable, and ties go to the matching headroom. The launch
        outlook then reads only the matching groups (and only ``instance_type``
        of each), and an idle node does not stand in for a launch.
        """
        shaped = bool(instance_type) or gpu_count > 0
        wanted = blocks.normalize_instance_type(instance_type)[0] if instance_type else None
        reader = LaunchOutlookReader(lambda: CapacityChecker(self.config))
        outlooks: dict[str, LaunchOutlook] = {}
        eligible: list[tuple[tuple[float, int, int, str], dict[str, Any]]] = []
        ineligible: list[dict[str, str]] = []
        shape_ineligible = False
        for cap in capacities:
            pcs = cap.pcs
            if pcs is None or not pcs.deployed:
                reason = pcs.errors[0] if pcs and pcs.errors else "AWS PCS is not deployed"
                ineligible.append({"region": cap.region, "reason": reason})
                continue
            headroom = pcs.headroom
            idle = pcs.slurm_idle_nodes
            exhausted = headroom == 0 and not idle
            penalty = 0.0
            shape: dict[str, Any] | None = None
            scored_signals = list(pcs.unavailable_signals)
            groups_read = "nodes" not in pcs.unavailable_signals or bool(pcs.node_groups)
            if shaped and groups_read:
                shape = self._pcs_shape(cap, pcs, instance_type, gpu_count)
                if shape is None:
                    reason = _no_pcs_group_reason(instance_type, gpu_count)
                    ineligible.append({"region": cap.region, "reason": reason})
                    shape_ineligible = True
                    continue
                headroom = shape["matching_headroom"]
                exhausted = headroom is not None and headroom < shape["required_instances"]
                if headroom is None and "nodes" not in pcs.unavailable_signals:
                    penalty += _TELEMETRY_MISSING_SIGNAL_PENALTY
                elif headroom is not None and "nodes" in scored_signals:
                    # The node groups were read, so ``nodes`` only says some group's
                    # maximum is unknown; every matching group's is known here, and
                    # an unrelated group's unknown maximum says nothing about the shape.
                    scored_signals.remove("nodes")
            outlook = outlooks[cap.region] = reader.region_outlook(
                cap.region,
                pcs,
                node_groups=None if shape is None else shape["matching_node_groups"],
                instance_type=wanted,
            )
            if not pcs.healthy:
                penalty += _TELEMETRY_MISSING_SIGNAL_PENALTY
            if exhausted:
                penalty += _TELEMETRY_MISSING_SIGNAL_PENALTY / 2
            score = (
                penalty
                + len(scored_signals) * _TELEMETRY_MISSING_SIGNAL_PENALTY
                + (pcs.slurm_pending_jobs or 0) * 10
                + (pcs.slurm_running_jobs or 0) * 5
                + outlook.penalty
            )
            entry = {
                "region": cap.region,
                "score": score,
                "queue_depth": cap.queue_depth,
                "gpu_utilization": cap.gpu_utilization,
                "telemetry_status": cap.telemetry_status,
                "telemetry_errors": (cap.telemetry_errors + pcs.errors) or None,
                "unavailable_scored_signals": len(scored_signals),
                "healthy": pcs.healthy,
                "headroom": pcs.headroom,
                "exhausted": exhausted,
                "launch_outlook": asdict(outlook),
                "pcs": asdict(pcs),
            }
            if shape is not None:
                entry.update(shape)
            eligible.append(((score, -(headroom or 0), -(idle or 0), cap.region), entry))

        if not eligible:
            raise self._no_eligible_region("AWS PCS", ineligible, "pcs", shape_ineligible)

        eligible.sort(key=lambda item: item[0])
        ranked = [entry for _key, entry in eligible]
        best = ranked[0]
        pcs = next(cap for cap in capacities if cap.region == best["region"]).pcs
        assert pcs is not None  # nosec B101  # eligible entries all carry a cluster

        reasons = _pcs_reasons(pcs, best)
        reasons.extend(_launch_outlook_reasons(eligible, outlooks, best["region"]))
        return {
            "region": best["region"],
            "reason": ", ".join(reasons),
            "score": best["score"],
            "backend": BACKEND_PCS,
            "scoring_method": "pcs",
            "queue_depth": best["queue_depth"],
            "gpu_utilization": best["gpu_utilization"],
            "telemetry_status": best["telemetry_status"],
            "telemetry_errors": best["telemetry_errors"],
            "launch_outlook": best["launch_outlook"],
            "pcs": best["pcs"],
            "all_regions": ranked,
            "ineligible_regions": ineligible,
        }


def _launch_outlook_reasons(
    ranked: list[tuple[tuple[float, int, int, str], dict[str, Any]]],
    outlooks: dict[str, LaunchOutlook],
    winner: str,
) -> list[str]:
    """The PCS ranking's EC2 capacity notes: the winner's outlook and the Region it passed.

    ``ranked`` holds each Region's sort key and entry. The Region that would
    have won had no launch outlook been scored is named when it is not the
    winner, since the outlook then decided the pick.
    """
    reasons = []
    note = outlook_reason(outlooks[winner])
    if note is not None:
        reasons.append(note)

    def without_outlook(
        item: tuple[tuple[float, int, int, str], dict[str, Any]],
    ) -> tuple[float, int, int, str]:
        """The Region's sort key with its launch outlook taken out of the score."""
        (score, headroom_key, idle_key, region), _entry = item
        return (score - outlooks[region].penalty, headroom_key, idle_key, region)

    passed = min(ranked, key=without_outlook)[0][3]
    if passed != winner:
        reasons.append(
            f"ranked ahead of {passed}, whose EC2 launch outlook is {outlooks[passed].outlook}"
        )
    return reasons


def _no_pcs_group_reason(instance_type: str | None, gpu_count: int) -> str:
    """Why a Region whose PCS node groups were read cannot launch the asked-for shape."""
    what = instance_type or "an instance type"
    return f"no PCS compute node group launches {what}{' with GPUs' if gpu_count > 0 else ''}"


def _pcs_reasons(pcs: PcsCapacity, best: dict[str, Any]) -> list[str]:
    """The human reasons for the PCS ranking's winner."""
    reasons = []
    if "cluster" in pcs.unavailable_signals:
        reasons.append("PCS cluster could not be read")
    elif pcs.healthy:
        reasons.append("PCS cluster ACTIVE")
    else:
        reasons.append(f"PCS cluster {pcs.status or 'in an unknown state'}")
    if "nodes" in pcs.unavailable_signals and not pcs.node_groups:
        reasons.append("node groups unreadable")
    elif pcs.headroom is None:
        reasons.append(f"{pcs.running_nodes} compute nodes launched, headroom unknown")
    else:
        reasons.append(
            f"{pcs.running_nodes} of {'unknown' if pcs.max_nodes is None else pcs.max_nodes} "
            "compute nodes launched, "
            f"{pcs.headroom} more can launch"
        )
    if pcs.inactive_node_groups:
        reasons.append(f"node groups not ACTIVE: {', '.join(pcs.inactive_node_groups)}")
    if "matching_node_groups" in best:
        room = best["matching_headroom"]
        reasons.append(
            f"{'unknown' if room is None else room} more instances can launch in "
            f"{', '.join(best['matching_node_groups'])} (needs {best['required_instances']})"
        )
    if "slurm" in pcs.unavailable_signals:
        reasons.append("Slurm status unavailable")
    else:
        pending = pcs.slurm_pending_jobs or 0
        reasons.append("no pending Slurm jobs" if pending == 0 else f"{pending} pending Slurm jobs")
        if pcs.slurm_idle_nodes:
            reasons.append(f"{pcs.slurm_idle_nodes} idle Slurm nodes")
    if best["exhausted"]:
        reasons.append("at capacity: new work would wait")
    return reasons


def compute_price_trend(prices: list[float]) -> dict[str, Any]:
    """
    Compute a linear regression trend over a price time series.

    Prices are assumed to be ordered most-recent-first (as returned by
    the EC2 spot price history API). The series is reversed internally
    so the slope represents change over time (positive = prices rising).

    Args:
        prices: List of price points, most recent first.

    Returns:
        Dict with:
          slope: price change per sample period (positive = rising)
          normalized_slope: slope / mean_price (scale-independent, -1 to 1 clamped)
          price_changes: number of distinct price transitions (proxy for volatility)
          direction: "rising", "falling", or "stable"
    """
    if len(prices) < 2:
        return {
            "slope": 0.0,
            "normalized_slope": 0.0,
            "price_changes": 0,
            "direction": "stable",
        }

    # Reverse so index 0 = oldest, index N = newest
    series = list(reversed(prices))
    n = len(series)

    # Count distinct price transitions (proxy for interruption frequency)
    price_changes = sum(1 for i in range(1, n) if series[i] != series[i - 1])

    # Linear regression: slope of price over time
    x_mean = (n - 1) / 2.0
    y_mean = statistics.mean(series)

    numerator = sum((i - x_mean) * (series[i] - y_mean) for i in range(n))
    denominator = sum((i - x_mean) ** 2 for i in range(n))

    if denominator == 0 or y_mean == 0:
        return {
            "slope": 0.0,
            "normalized_slope": 0.0,
            "price_changes": price_changes,
            "direction": "stable",
        }

    slope = numerator / denominator
    normalized = max(-1.0, min(1.0, slope / y_mean))

    if normalized > 0.05:
        direction = "rising"
    elif normalized < -0.05:
        direction = "falling"
    else:
        direction = "stable"

    return {
        "slope": round(slope, 6),
        "normalized_slope": round(normalized, 4),
        "price_changes": price_changes,
        "direction": direction,
    }


def compute_weighted_score(
    spot_placement_score: float = 0.0,
    spot_price_ratio: float = 1.0,
    queue_depth: int = 0,
    gpu_utilization: float = 0.0,
    running_jobs: int = 0,
    capacity_block_trend: float = 0.0,
    *,
    weights: dict[str, float] | None = None,
) -> float:
    """
    Compute a weighted recommendation score for a region. Lower is better.

    Combines multiple capacity signals into a single score using configurable
    weights. Each signal is normalized to 0-1 where 0 is best, then weighted.

    Args:
        spot_placement_score: Normalized spot placement score (0-1, higher = better availability)
        spot_price_ratio: Spot price / on-demand price (0-1, lower = better savings)
        queue_depth: Number of pending jobs in the region's queue
        gpu_utilization: GPU utilization percentage (0-100)
        running_jobs: Number of currently running jobs
        capacity_block_trend: Trend of capacity block offerings over the window EC2
            answers (about nine days; -1 to 1). Positive means capacity is growing
            (regression slope positive), negative means shrinking. Derived from linear
            regression over daily offering counts from the
            describe-capacity-block-offerings API.
        weights: Optional custom weights dict. Keys: spot_placement, spot_price,
                 queue_depth, gpu_utilization, running_jobs, capacity_blocks.
                 Values should sum to 1.0.

    Returns:
        Weighted score (lower is better, range roughly 0-1)
    """
    w = weights or DEFAULT_SIGNAL_WEIGHTS

    # Normalize each signal to 0-1 where 0 is best
    # Spot placement: invert (high score = good, so 1 - score = low = good)
    norm_spot = 1.0 - min(max(spot_placement_score, 0.0), 1.0)

    # Spot price ratio: already 0-1 where lower is better
    norm_price = min(max(spot_price_ratio, 0.0), 1.0)

    # Queue depth: normalize with diminishing returns (0 = best)
    # Use tanh-like curve: depth / (depth + k) where k controls sensitivity
    norm_queue = queue_depth / (queue_depth + 10.0) if queue_depth >= 0 else 0.0

    # GPU utilization: normalize 0-100 to 0-1
    norm_gpu = min(max(gpu_utilization, 0.0), 100.0) / 100.0

    # Running jobs: normalize with diminishing returns
    norm_jobs = running_jobs / (running_jobs + 20.0) if running_jobs >= 0 else 0.0

    # Capacity block trend: invert and shift from [-1,1] to [0,1]
    # trend +1 (growing) → 0.0 (best), trend -1 (shrinking) → 1.0 (worst)
    clamped_trend = min(max(capacity_block_trend, -1.0), 1.0)
    norm_blocks = (1.0 - clamped_trend) / 2.0

    score = (
        w["spot_placement"] * norm_spot
        + w["spot_price"] * norm_price
        + w["queue_depth"] * norm_queue
        + w["gpu_utilization"] * norm_gpu
        + w["running_jobs"] * norm_jobs
        + w.get("capacity_blocks", 0) * norm_blocks
    )

    return round(score, 4)


def get_multi_region_capacity_checker(
    config: GCOConfig | None = None,
) -> MultiRegionCapacityChecker:
    """Get a configured multi-region capacity checker instance."""
    return MultiRegionCapacityChecker(config)
