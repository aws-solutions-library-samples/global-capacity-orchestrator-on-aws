"""The security figure: the six controls on a backend request, and the two
request paths with the controls that act at each hop.

The controls are the README's "Security Model" list, in its order; a control's
badge is its position in :data:`CONTROLS`, and each hop names the controls that
act there by those numbers.
"""

from __future__ import annotations

from dataclasses import dataclass

from diagrams.reference_diagrams._svg import (
    COMPUTE,
    DETAIL_SIZE,
    KUBERNETES,
    MUTED,
    NETWORK,
    NEUTRAL,
    PAD,
    SECTION,
    SECURITY,
    Canvas,
    Style,
    wrap,
)

FILE = "gco-architecture-security.svg"
TITLE = "GCO security model: six controls and the authenticated request flow"
DESCRIPTION = (
    "Six controls protect a backend request: IAM authentication at API Gateway, TLS trust "
    "separation, a request-bound HMAC, private backend exposure, freshness and integrity "
    "validation in the backend middleware, and IRSA or EKS Pod Identity for pod-level AWS "
    "access. A request takes the global path through API Gateway, a Lambda proxy and Global "
    "Accelerator in the commercial aws partition, or the regional path through a Regional API "
    "Gateway and a VPC Lambda proxy in every partition. Both reach the Region's internal "
    "Application Load Balancer, the pod's TLS proxy and the authentication middleware."
)


@dataclass(frozen=True)
class Control:
    """One of the numbered controls: its name and what it does."""

    title: str
    text: str
    style: Style


@dataclass(frozen=True)
class Hop:
    """One hop of a request path and the controls (by number) that act there."""

    title: str
    detail: str
    style: Style
    controls: tuple[int, ...] = ()


CONTROLS: tuple[Control, ...] = (
    Control(
        "IAM authentication",
        "API Gateway validates the caller's AWS credentials (SigV4). "
        "The caller needs execute-api:Invoke in its own IAM policy.",
        SECURITY,
    ),
    Control(
        "TLS trust separation",
        "AWS-managed TLS at API Gateway, a deployment-local private root from the "
        "proxies to the ALB, and a cluster-local CA behind it.",
        NETWORK,
    ),
    Control(
        "Request-bound HMAC",
        "A trusted Lambda signs the timestamp, nonce, method, target and body digest "
        "with a rotating key that is never transmitted.",
        COMPUTE,
    ),
    Control(
        "Private backend exposure",
        "Regional ALBs are internal, and the EKS API endpoint is private by default.",
        NETWORK,
    ),
    Control(
        "Freshness and integrity validation",
        "Backend middleware rejects stale, altered or replayed envelopes "
        "before a service handles the request.",
        KUBERNETES,
    ),
    Control(
        "IRSA / EKS Pod Identity",
        "Pods receive scoped AWS permissions without static credentials.",
        SECURITY,
    ),
)

GLOBAL_PATH: tuple[Hop, ...] = (
    Hop("Caller", "Signs with AWS credentials (SigV4)", NEUTRAL),
    Hop("Amazon API Gateway", "AWS-managed TLS, IAM authorization", NETWORK, (1, 2)),
    Hop("Lambda proxy", "Signs the HMAC envelope", COMPUTE, (3,)),
    Hop("AWS Global Accelerator", "TCP 443 pass-through", NETWORK),
)
REGIONAL_PATH: tuple[Hop, ...] = (
    Hop("Caller or aggregator", "Signs with AWS credentials (SigV4)", NEUTRAL),
    Hop("Regional API Gateway", "AWS-managed TLS, IAM authorization", NETWORK, (1, 2)),
    Hop("VPC Lambda proxy", "Signs the HMAC envelope", COMPUTE, (3,)),
)
SHARED_PATH: tuple[Hop, ...] = (
    Hop(
        "Internal Application Load Balancer",
        "Terminates private-root TLS; has no public address",
        NETWORK,
        (2, 4),
    ),
    Hop("Pod TLS proxy", "Re-encrypted HTTPS from the ALB, then pod loopback", KUBERNETES, (2,)),
    Hop(
        "Authentication middleware", "Checks the envelope before the service runs", KUBERNETES, (5,)
    ),
    Hop("Platform service", "Calls AWS APIs with its pod's own role", KUBERNETES, (6,)),
)

WIDTH = 1200
_TOP = 24
_HOP_HEIGHT = 46
_HOP_GAP = 22
_CARD_HEIGHT = 68


def _hops(canvas: Canvas, hops: tuple[Hop, ...], x: float, y: float, width: float) -> float:
    """Draw ``hops`` downwards from ``y``, joined by arrows; return the last one's bottom."""
    centre = x + width / 2
    for index, hop in enumerate(hops):
        if index:
            canvas.line((centre, y - _HOP_GAP), (centre, y))
        canvas.tile(x, y, width, hop.title, [hop.detail], style=hop.style, refs=hop.controls)
        y += _HOP_HEIGHT + _HOP_GAP
    return y - _HOP_GAP


def render() -> str:
    """The security figure as an SVG document."""
    levels = len(GLOBAL_PATH) + len(SHARED_PATH)
    flow_height = 58 + levels * _HOP_HEIGHT + (levels - 1) * _HOP_GAP + 20
    height = _TOP + flow_height + 40
    canvas = Canvas(WIDTH, title=TITLE, description=DESCRIPTION)

    canvas.group(24, _TOP, 512, flow_height, "Controls", colour=SECTION)
    card_gap = (flow_height - 44 - 16 - len(CONTROLS) * _CARD_HEIGHT) / (len(CONTROLS) - 1)
    for index, control in enumerate(CONTROLS):
        lines = wrap(control.text, 474 - 2 * PAD, DETAIL_SIZE)
        canvas.tile(
            46,
            _TOP + 44 + index * (_CARD_HEIGHT + card_gap),
            474,
            control.title,
            lines,
            style=control.style,
            height=_CARD_HEIGHT,
            badge=index + 1,
        )

    canvas.group(560, _TOP, 616, flow_height, "Request flow", colour=SECTION)
    first = _TOP + 58
    canvas.text(
        580, first - 10, "Global path: commercial aws partition", size=DETAIL_SIZE, fill=MUTED
    )
    canvas.text(880, first - 10, "Regional path: every partition", size=DETAIL_SIZE, fill=MUTED)
    global_bottom = _hops(canvas, GLOBAL_PATH, 580, first, 280)
    regional_bottom = _hops(canvas, REGIONAL_PATH, 880, first, 276)
    shared_top = global_bottom + _HOP_GAP
    canvas.line((720, global_bottom), (720, shared_top))
    canvas.line((1018, regional_bottom), (1018, shared_top))
    _hops(canvas, SHARED_PATH, 580, shared_top, 576)

    canvas.footer(
        height,
        "Numbers on a hop are the controls that act there. Generated by "
        "diagrams/reference_diagrams; regenerate with `python diagrams/generate.py --reference-only`.",
    )
    return canvas.render(height)
