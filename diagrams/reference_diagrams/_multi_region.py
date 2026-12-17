"""The multi-Region figure: who deploys and who calls GCO, the global entry
path in the commercial ``aws`` partition, one cluster per Region, and the state
the Regions share.
"""

from __future__ import annotations

from diagrams.reference_diagrams._svg import (
    AWS_CLOUD,
    COMPUTE,
    DATABASE,
    DETAIL_SIZE,
    INTEGRATION,
    MUTED,
    NETWORK,
    NEUTRAL,
    REGION,
    SECTION,
    SECURITY,
    STORAGE,
    Canvas,
    Style,
)

FILE = "gco-architecture-multi-region.svg"
TITLE = "GCO multi-Region architecture: global control plane and workload entry"
DESCRIPTION = (
    "Platform engineers deploy every stack from one AWS CDK app. Users sign requests with "
    "SigV4 to an edge-optimized Amazon API Gateway; Lambda proxies add a short-lived HMAC "
    "envelope with a rotating key from AWS Secrets Manager and forward through AWS Global "
    "Accelerator to a healthy Region. Each Region has an internal Application Load Balancer "
    "in front of an Amazon EKS Auto Mode cluster. The Regions share the global stack's "
    "DynamoDB tables, S3 buckets, capacity poller and CloudWatch monitoring."
)

#: How many Regions the figure draws; a deployment has one regional stack per Region.
REGIONS = 3

#: What a Region's cluster holds, a line each.
CLUSTER_LINES: tuple[str, ...] = (
    "NodePools for GPU, Trainium,",
    "Inferentia and CPU instances",
    "Platform services and workloads",
)

#: What the global and monitoring stacks hold for every Region: title, detail lines, style.
SHARED_STATE: tuple[tuple[str, tuple[str, str], Style], ...] = (
    ("Amazon DynamoDB", ("Jobs, inference endpoints,", "capacity history"), DATABASE),
    ("Amazon S3", ("Model weights and the", "cluster shared bucket"), STORAGE),
    ("Capacity poller", ("Spot scores, Capacity", "Blocks, launch outcomes"), COMPUTE),
    ("Amazon CloudWatch", ("Dashboard, alarms and", "alert topics"), INTEGRATION),
)

WIDTH = 1200
_CLOUD_X = 228
_CLOUD_TOP = 92
_CONTENT_X = _CLOUD_X + 20
_CONTENT_WIDTH = WIDTH - 16 - 20 - _CONTENT_X
_ENTRY_TOP = _CLOUD_TOP + 44
_ENTRY_WIDTH = 272
_ENTRY_HEIGHT = 61
_REGION_GAP = 20
_REGION_WIDTH = (_CONTENT_WIDTH - _REGION_GAP * (REGIONS - 1)) / REGIONS
_REGIONS_TOP = _ENTRY_TOP + 176
_BUS_Y = _REGIONS_TOP - 22


def _region_x(index: int) -> float:
    return _CONTENT_X + index * (_REGION_WIDTH + _REGION_GAP)


def _actors(canvas: Canvas) -> None:
    """The people outside AWS: who deploys (1, 2) and who calls (3)."""
    deploy_y = _ENTRY_TOP + 110
    canvas.tile(
        16,
        _ENTRY_TOP,
        188,
        "Platform engineers",
        ["Configure cdk.json and", "drive the gco CLI"],
        style=NEUTRAL,
        badge=1,
    )
    canvas.line((110, _ENTRY_TOP + _ENTRY_HEIGHT), (110, deploy_y))
    canvas.tile(
        16,
        deploy_y,
        188,
        "AWS CDK app",
        ["gco stacks deploy-all", "deploys every stack"],
        style=NEUTRAL,
        badge=2,
    )
    canvas.line((204, deploy_y + 30), (_CLOUD_X, deploy_y + 30))
    canvas.tile(
        _CONTENT_X,
        16,
        _ENTRY_WIDTH,
        "Users",
        ["gco CLI, MCP server or a SigV4 client"],
        style=NEUTRAL,
        badge=3,
    )
    canvas.line((_CONTENT_X + _ENTRY_WIDTH / 2, 62), (_CONTENT_X + _ENTRY_WIDTH / 2, _ENTRY_TOP))


def _entry_path(canvas: Canvas) -> float:
    """API Gateway, the Lambda proxies and Global Accelerator; returns the accelerator's centre."""
    last = _region_x(REGIONS - 1) + _REGION_WIDTH / 2 - _ENTRY_WIDTH / 2
    middle = (_CONTENT_X + last) / 2
    arrow_y = _ENTRY_TOP + _ENTRY_HEIGHT / 2
    canvas.tile(
        _CONTENT_X,
        _ENTRY_TOP,
        _ENTRY_WIDTH,
        "Amazon API Gateway",
        ["Edge-optimized endpoint", "IAM (SigV4) authorization"],
        style=NETWORK,
        badge=4,
    )
    canvas.line((_CONTENT_X + _ENTRY_WIDTH, arrow_y), (middle, arrow_y))
    canvas.tile(
        middle,
        _ENTRY_TOP,
        _ENTRY_WIDTH,
        "AWS Lambda proxies",
        ["Sign each request with a", "short-lived HMAC envelope"],
        style=COMPUTE,
        badge=5,
    )
    canvas.line((middle + _ENTRY_WIDTH, arrow_y), (last, arrow_y))
    canvas.tile(
        last,
        _ENTRY_TOP,
        _ENTRY_WIDTH,
        "AWS Global Accelerator",
        ["TCP 443 over the AWS backbone", "to a healthy Region"],
        style=NETWORK,
        badge=6,
    )
    secret_top = _ENTRY_TOP + _ENTRY_HEIGHT + 24
    canvas.line(
        (middle + _ENTRY_WIDTH / 2, _ENTRY_TOP + _ENTRY_HEIGHT),
        (middle + _ENTRY_WIDTH / 2, secret_top),
    )
    canvas.tile(
        middle,
        secret_top,
        _ENTRY_WIDTH,
        "AWS Secrets Manager",
        ["Rotating HMAC signing key"],
        style=SECURITY,
    )
    return last + _ENTRY_WIDTH / 2


def _region(canvas: Canvas, x: float) -> float:
    """One Region: its load balancer (7) and its cluster (8); returns the Region's bottom."""
    mark = canvas.mark()
    inner_x = x + 16
    inner_width = _REGION_WIDTH - 32
    centre = x + _REGION_WIDTH / 2
    alb_top = _REGIONS_TOP + 38
    canvas.tile(
        inner_x,
        alb_top,
        inner_width,
        "Application Load Balancer",
        ["Internal; HTTPS 443 only"],
        style=NETWORK,
        badge=7,
    )
    cluster_top = alb_top + 46 + 24
    canvas.line((centre, alb_top + 46), (centre, cluster_top))
    cluster_height = 34 + 15 * len(CLUSTER_LINES) + 12
    canvas.group(
        inner_x,
        cluster_top,
        inner_width,
        cluster_height,
        "Amazon EKS Auto Mode",
        colour=COMPUTE.stroke,
        badge=8,
    )
    for index, line in enumerate(CLUSTER_LINES):
        canvas.text(
            inner_x + 14,
            cluster_top + 46 + 15 * index,
            canvas.fit(line, inner_width - 28, DETAIL_SIZE),
            size=DETAIL_SIZE,
            fill=MUTED,
        )
    bottom = cluster_top + cluster_height + 16
    canvas.group(
        x,
        _REGIONS_TOP,
        _REGION_WIDTH,
        bottom - _REGIONS_TOP,
        "Region",
        colour=REGION,
        dashed=True,
        behind=mark,
    )
    return bottom


def _shared_state(canvas: Canvas, top: float) -> float:
    """What every Region shares (9): state, the capacity poller and monitoring; returns its bottom."""
    gap = 12
    width = (_CONTENT_WIDTH - 32 - gap * (len(SHARED_STATE) - 1)) / len(SHARED_STATE)
    canvas.group(
        _CONTENT_X,
        top,
        _CONTENT_WIDTH,
        36 + 61 + 16,
        "Shared by every Region: the global and monitoring stacks",
        colour=SECTION,
        badge=9,
    )
    for index, (title, lines, style) in enumerate(SHARED_STATE):
        canvas.tile(
            _CONTENT_X + 16 + index * (width + gap), top + 36, width, title, lines, style=style
        )
    return top + 36 + 61 + 16


def render() -> str:
    """The multi-Region figure as an SVG document."""
    canvas = Canvas(WIDTH, title=TITLE, description=DESCRIPTION)
    start = canvas.mark()
    _actors(canvas)
    accelerator = _entry_path(canvas)

    # Global Accelerator fans out to every Region's load balancer.
    centres = [_region_x(index) + _REGION_WIDTH / 2 for index in range(REGIONS)]
    regions_bottom = max(_region(canvas, _region_x(index)) for index in range(REGIONS))
    canvas.line((accelerator, _ENTRY_TOP + _ENTRY_HEIGHT), (accelerator, _BUS_Y), arrow=False)
    canvas.line((centres[0], _BUS_Y), (centres[-1], _BUS_Y), arrow=False)
    for centre in centres:
        canvas.line((centre, _BUS_Y), (centre, _REGIONS_TOP + 38))

    shared_top = regions_bottom + 30
    for centre in centres:
        canvas.line((centre, regions_bottom), (centre, shared_top), dashed=True)
    cloud_bottom = _shared_state(canvas, shared_top) + 20
    canvas.group(
        _CLOUD_X,
        _CLOUD_TOP,
        WIDTH - 16 - _CLOUD_X,
        cloud_bottom - _CLOUD_TOP,
        "AWS Cloud",
        colour=AWS_CLOUD,
        behind=start,
    )
    height = cloud_bottom + 34
    canvas.footer(
        height,
        "The global path of the commercial aws partition; other partitions enter through each "
        "Region's API Gateway. Generated by diagrams/reference_diagrams; regenerate with "
        "`python diagrams/generate.py --reference-only`.",
    )
    return canvas.render(height)
