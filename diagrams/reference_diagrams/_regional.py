"""The regional figure: one Region's EKS Auto Mode cluster with its NodePools
and platform services, the two ways a request reaches it, and the AWS services
around it.

The NodePool rows and the ``gco-system`` rows are read from the manifests
(:mod:`diagrams.reference_diagrams._inventory`), so the figure follows them.
What is written here is what the manifests cannot say: a line about each
platform service (:data:`SERVICE_NOTES`), the pools a templated manifest
renders at deploy time (:data:`TEMPLATED_POOLS`) and the storage boxes
(:data:`STORAGE`). A platform service or a storage manifest this module does
not describe stops generation with the name to add.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from diagrams.reference_diagrams._inventory import Inventory, InventoryError
from diagrams.reference_diagrams._svg import (
    AWS_CLOUD,
    COMPUTE,
    DATABASE,
    DETAIL_SIZE,
    INTEGRATION,
    KUBERNETES,
    MUTED,
    NETWORK,
    REGION,
    ROW_DETAIL_SIZE,
    SECTION,
    STORAGE,
    Canvas,
    Style,
    wrap,
)

FILE = "gco-architecture-regional.svg"
TITLE = "GCO regional architecture: one Region's EKS Auto Mode cluster and the services around it"
DESCRIPTION = (
    "Inside a Region, an internal Application Load Balancer receives requests from AWS Global "
    "Accelerator and from the Regional API Gateway's proxy Lambda, and routes them to the "
    "platform services of an Amazon EKS Auto Mode cluster. The cluster runs the built-in and "
    "GCO NodePools, the gco-system services, and jobs and inference endpoints. Around it are "
    "the Region's job queue, shared DynamoDB tables and CloudWatch, the file systems, buckets, "
    "cache and database that workloads use, and the opt-in AWS PCS and SageMaker HyperPod "
    "capacity backends."
)


@dataclass(frozen=True)
class Box:
    """A titled box of one detail line."""

    title: str
    detail: str
    style: Style


#: What each platform service does, by the name of its Deployment or ScaledJob.
SERVICE_NOTES: dict[str, str] = {
    "health-monitor": "Cluster health and utilization API",
    "manifest-processor": "Validates and applies manifests",
    "inference-monitor": "Reconciles inference endpoints",
    "inference-proxy": "Authenticated streaming for /inference",
    "cost-monitor": "OpenCost reports and the cost API",
    "sqs-queue-processor": "KEDA ScaledJob for the SQS job queue",
}

#: The NodePools EKS Auto Mode creates itself; no manifest declares them.
BUILT_IN_POOLS: tuple[tuple[str, str], ...] = (
    ("system", "built into EKS Auto Mode, for cluster add-ons"),
    ("general-purpose", "built into EKS Auto Mode, for general CPU workloads"),
)

#: NodePool manifests the regional stack fills in at deploy time: the row that stands for each.
TEMPLATED_POOLS: dict[str, tuple[str, str]] = {
    "48-nodepool-local-zones.yaml": (
        "local-zone-<zone>-*",
        "opt-in: a CPU and a GPU pool in each AWS Local Zone",
    ),
}

WORKLOADS: tuple[Box, ...] = (
    Box("Training and batch jobs", "gco-jobs namespace", KUBERNETES),
    Box("Job DAG pipelines", "gco-jobs namespace", KUBERNETES),
    Box("Inference endpoints", "gco-inference namespace", KUBERNETES),
)

REGIONAL_SERVICES: tuple[Box, ...] = (
    Box("Amazon SQS", "Job queue and dead-letter queue", INTEGRATION),
    Box("Amazon DynamoDB", "Shared tables, in the global Region", DATABASE),
    Box("Amazon CloudWatch", "Metrics, logs and alarms", INTEGRATION),
)

#: The storage boxes, each with the storage manifests it stands for.
STORAGE_BOXES: tuple[tuple[Box, tuple[str, ...]], ...] = (
    (Box("Amazon EFS", "Shared volumes for outputs and models", STORAGE), ("20-storage-efs.yaml",)),
    (
        Box("Amazon FSx for Lustre", "Opt-in; directories can link to S3 prefixes", STORAGE),
        ("21-storage-fsx.yaml",),
    ),
    (
        Box("Regional shared bucket", "Amazon S3; rebuilt by gco upgrade", STORAGE),
        ("27-storage-regional-shared-bucket.yaml",),
    ),
    (
        Box("Regional persistent bucket", "Amazon S3; datasets; kept by gco upgrade", STORAGE),
        ("27-storage-regional-persistent-bucket.yaml",),
    ),
    (
        Box("Cluster shared and model buckets", "Amazon S3, in the global stack", STORAGE),
        ("22-storage-cluster-shared-bucket.yaml",),
    ),
    (Box("Valkey cache", "Opt-in; ElastiCache Serverless", DATABASE), ("23-storage-valkey.yaml",)),
    (
        Box("Aurora pgvector", "Opt-in; Aurora Serverless v2 PostgreSQL", DATABASE),
        ("24-storage-aurora-pgvector.yaml",),
    ),
)

#: Storage manifests the figure leaves out, and why.
STORAGE_NOT_DRAWN: dict[str, str] = {
    "25-storage-observability-gp3.yaml": "the EBS StorageClass of the in-cluster monitoring stack",
    "26-storage-vector-store.yaml": "the opt-in vector store is a DynamoDB global table",
    "28-storage-slurm-gp3.yaml": "the EBS StorageClass of the opt-in Slurm cluster",
}

CAPACITY_BACKENDS: tuple[Box, ...] = (
    Box("AWS PCS", "Slurm cluster, new or one you already run", COMPUTE),
    Box("Amazon SageMaker HyperPod", "Instance groups join this cluster", COMPUTE),
)

WIDTH = 1200
_VPC_X = 48
_VPC_TOP = 150
_VPC_WIDTH = 752
_EKS_X = _VPC_X + 16
_EKS_WIDTH = _VPC_WIDTH - 32
_SECTION_X = _EKS_X + 16
_SECTION_WIDTH = _EKS_WIDTH - 32
_ROWS_X = _SECTION_X + 16
_ROWS_WIDTH = _SECTION_WIDTH - 32
_COLUMN_X = _VPC_X + _VPC_WIDTH + 16
_COLUMN_WIDTH = WIDTH - 48 - _COLUMN_X
_ENTRY_WIDTH = 260
_ALB_WIDTH = 352
_SERVICES_WIDTH = 430
_ROW_GAP = 5
_TILE_GAP = 8
_NAME_WIDTH = 170


def _pool_rows(inventory: Inventory) -> list[tuple[str, str]]:
    """Every NodePool row: the built-in pools, the manifests' pools, then the templated ones."""
    rows = list(BUILT_IN_POOLS)
    for pool in inventory.node_pools:
        instances = ", ".join(pool.instances)
        rows.append(
            (pool.name, f"{instances} (instance categories)" if pool.by_category else instances)
        )
    for manifest in inventory.templated_pool_manifests:
        if manifest not in TEMPLATED_POOLS:
            raise InventoryError(
                f"{manifest} holds no NodePool until the regional stack renders it; "
                f"describe its pools in TEMPLATED_POOLS ({__name__})"
            )
        rows.append(TEMPLATED_POOLS[manifest])
    return rows


def _service_rows(inventory: Inventory) -> list[tuple[str, str]]:
    """Every platform service with the line that says what it does."""
    missing = [name for name in inventory.platform_services if name not in SERVICE_NOTES]
    if missing:
        raise InventoryError(
            f"no SERVICE_NOTES entry ({__name__}) says what {', '.join(missing)} does"
        )
    return [(name, SERVICE_NOTES[name]) for name in inventory.platform_services]


def _check_storage(inventory: Inventory) -> None:
    """Every storage manifest is drawn as a box or named in :data:`STORAGE_NOT_DRAWN`."""
    described = {name for _, manifests in STORAGE_BOXES for name in manifests} | set(
        STORAGE_NOT_DRAWN
    )
    unknown = [name for name in inventory.storage_manifests if name not in described]
    if unknown:
        raise InventoryError(
            f"{', '.join(unknown)}: add a box to STORAGE_BOXES or a reason to "
            f"STORAGE_NOT_DRAWN ({__name__})"
        )


def _rows(
    canvas: Canvas, y: float, width: float, rows: Sequence[tuple[str, str]], *, mono: bool
) -> float:
    """Stack inventory rows downwards from ``y``; return the bottom of the last."""
    for name, detail in rows:
        lines = wrap(detail, width - _NAME_WIDTH - 20, ROW_DETAIL_SIZE, mono=mono)
        y += canvas.row(
            _ROWS_X, y, width, name, lines, style=KUBERNETES, name_width=_NAME_WIDTH, mono=mono
        )
        y += _ROW_GAP
    return y - _ROW_GAP


def _column(canvas: Canvas, y: float, label: str, boxes: Sequence[Box], *, badge: int) -> float:
    """A titled section of the right-hand column holding boxes; returns its bottom."""
    mark = canvas.mark()
    bottom = y + 36
    for box in boxes:
        bottom += canvas.tile(
            _COLUMN_X + 16, bottom, _COLUMN_WIDTH - 32, box.title, [box.detail], style=box.style
        )
        bottom += _TILE_GAP
    bottom += 16 - _TILE_GAP
    canvas.group(
        _COLUMN_X, y, _COLUMN_WIDTH, bottom - y, label, colour=SECTION, badge=badge, behind=mark
    )
    return bottom


def _entry(canvas: Canvas) -> float:
    """The two ways in, meeting at the load balancer; returns where the cluster starts."""
    entry = _VPC_TOP + 38
    alb_x = _EKS_X + _EKS_WIDTH - _ALB_WIDTH
    alb_centre = alb_x + _ALB_WIDTH / 2
    gateway_centre = _EKS_X + _ENTRY_WIDTH / 2
    canvas.tile(
        _EKS_X,
        88,
        _ENTRY_WIDTH,
        "Regional API Gateway",
        ["IAM (SigV4) authorization"],
        style=NETWORK,
        badge=6,
    )
    canvas.line((gateway_centre, 134), (gateway_centre, entry))
    canvas.tile(
        _EKS_X,
        entry,
        _ENTRY_WIDTH,
        "Regional API proxy Lambda",
        ["Private subnets; signs each request"],
        style=COMPUTE,
        badge=7,
    )
    canvas.line((_EKS_X + _ENTRY_WIDTH, entry + 23), (alb_x, entry + 23))
    canvas.tile(
        alb_x,
        entry,
        _ALB_WIDTH,
        "Internal Application Load Balancer",
        ["HTTPS 443 only; routes by path to the services"],
        style=NETWORK,
        badge=1,
    )
    canvas.text(alb_centre + 12, 104, "From AWS Global Accelerator", size=DETAIL_SIZE, fill=MUTED)
    canvas.text(alb_centre + 12, 119, "(commercial aws partition)", size=DETAIL_SIZE, fill=MUTED)
    canvas.line((alb_centre, 92), (alb_centre, entry))
    cluster_top = entry + 46 + 24
    canvas.line((alb_centre, entry + 46), (alb_centre, cluster_top))
    return cluster_top


def _cluster(
    canvas: Canvas,
    top: float,
    pool_rows: Sequence[tuple[str, str]],
    service_rows: Sequence[tuple[str, str]],
) -> float:
    """The EKS cluster: NodePools, then platform services beside the workloads; returns its bottom."""
    mark = canvas.mark()
    pools_top = top + 36
    pools_bottom = 14 + _rows(canvas, pools_top + 36, _ROWS_WIDTH, pool_rows, mono=True)
    canvas.group(
        _SECTION_X,
        pools_top,
        _SECTION_WIDTH,
        pools_bottom - pools_top,
        "NodePools",
        colour=SECTION,
        badge=3,
        behind=mark,
    )
    work_top = pools_bottom + 12
    work_mark = canvas.mark()
    workloads_x = _ROWS_X + _SERVICES_WIDTH + 16
    canvas.text(_ROWS_X, work_top + 50, "gco-system namespace", size=DETAIL_SIZE, fill=MUTED)
    canvas.text(workloads_x, work_top + 50, "Workload namespaces", size=DETAIL_SIZE, fill=MUTED)
    services_bottom = _rows(canvas, work_top + 60, _SERVICES_WIDTH, service_rows, mono=False)
    workloads_bottom = work_top + 60
    for box in WORKLOADS:
        workloads_bottom += canvas.tile(
            workloads_x,
            workloads_bottom,
            _ROWS_X + _ROWS_WIDTH - workloads_x,
            box.title,
            [box.detail],
            style=box.style,
        )
        workloads_bottom += _TILE_GAP
    work_bottom = max(services_bottom, workloads_bottom - _TILE_GAP) + 14
    canvas.group(
        _SECTION_X,
        work_top,
        _SECTION_WIDTH,
        work_bottom - work_top,
        "Workloads and platform services",
        colour=SECTION,
        badge=4,
        behind=work_mark,
    )
    bottom = work_bottom + 16
    canvas.group(
        _EKS_X,
        top,
        _EKS_WIDTH,
        bottom - top,
        "Amazon EKS Auto Mode cluster",
        colour=COMPUTE.stroke,
        badge=2,
        behind=mark,
    )
    return bottom


def render(inventory: Inventory) -> str:
    """The regional figure as an SVG document, drawn from ``inventory``."""
    pool_rows = _pool_rows(inventory)
    service_rows = _service_rows(inventory)
    _check_storage(inventory)
    canvas = Canvas(WIDTH, title=TITLE, description=DESCRIPTION)
    start = canvas.mark()

    cluster_top = _entry(canvas)
    cluster_bottom = _cluster(canvas, cluster_top, pool_rows, service_rows)
    vpc_bottom = cluster_bottom + 16

    # What the cluster uses, beside the VPC: an arrow from the cluster to each section.
    top: float = _VPC_TOP
    for label, boxes, badge, dashed in (
        ("Regional AWS services", REGIONAL_SERVICES, 8, False),
        ("Storage and data", [box for box, _ in STORAGE_BOXES], 5, False),
        ("Opt-in capacity backends", CAPACITY_BACKENDS, 9, True),
    ):
        bottom = _column(canvas, top, label, boxes, badge=badge)
        y = min(max((top + bottom) / 2, cluster_top + 24), cluster_bottom - 24)
        canvas.line((_EKS_X + _EKS_WIDTH, y), (_COLUMN_X, y), dashed=dashed)
        top = bottom + 14
    column_bottom = top - 14

    canvas.group(
        _VPC_X,
        _VPC_TOP,
        _VPC_WIDTH,
        vpc_bottom - _VPC_TOP,
        "VPC",
        colour=NETWORK.stroke,
        behind=start,
    )
    region_bottom = max(vpc_bottom, column_bottom) + 16
    canvas.group(
        32, 52, WIDTH - 64, region_bottom - 52, "Region", colour=REGION, dashed=True, behind=start
    )
    canvas.group(16, 16, WIDTH - 32, region_bottom, "AWS Cloud", colour=AWS_CLOUD, behind=start)
    height = region_bottom + 16 + 34
    canvas.footer(
        height,
        "NodePools and gco-system services are read from lambda/kubectl-applier-simple/manifests. "
        "Generated by diagrams/reference_diagrams; regenerate with "
        "`python diagrams/generate.py --reference-only`.",
    )
    return canvas.render(height)
