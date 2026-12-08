"""AWS Local Zones as opt-in capacity for a Region's cluster (cdk.json ``local_zones``).

A Local Zone extends its parent Region into a metro area with its own EC2
capacity. EKS Auto Mode can launch nodes there for a cluster whose control
plane stays in the Region, so a Local Zone adds instances (and Capacity
Blocks) the Region's Availability Zones may not have.

Deployment opt-in: the ``local_zones`` block names each zone and the CIDR of
its subnet. For every zone of a Region, the regional stack creates a private
subnet outside the VPC's subnet groups (so no ``PRIVATE_WITH_EGRESS``
selection ever picks it), routes its egress through the Region's NAT gateway,
and the kubectl applier creates one Auto Mode NodeClass and two NodePools
(CPU and NVIDIA GPU) from :func:`render_local_zone_manifests`.

Workload opt-in: every Local Zone node carries the ``gco.aws/local-zone``
taint, so a pod lands there only when it tolerates it.
``gco jobs submit --local-zone ZONE`` pins a submission to one zone
(:func:`apply_local_zone`); ``--allow-local-zones`` lets it overflow into the
Region's Local Zones when the Region's own zones cannot place it
(:func:`apply_local_zone_overflow`). Workloads that do neither never run in
a Local Zone, so their latency to the Region's services is unchanged.

The module imports nothing from CDK, so the CLI, the stacks and the tests
share one copy of the rules (docs/LOCAL_ZONES.md).
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import yaml

#: The cdk.json context key of the block.
LOCAL_ZONES_CONTEXT_KEY = "local_zones"

#: Node label, taint key, NodeClass/NodePool label and subnet tag; the value
#: is the zone's name (``us-west-2-lax-1a``).
LOCAL_ZONE_LABEL = "gco.aws/local-zone"

#: The well-known zone label every node carries; ``--local-zone`` selects it.
ZONE_LABEL = "topology.kubernetes.io/zone"

#: Gates 48-nodepool-local-zones.yaml: replaced with the rendered NodeClasses
#: and NodePools when the Region has a Local Zone, left unreplaced (so the
#: applier skips the file) when it has none.
LOCAL_ZONE_NODE_POOLS_PLACEHOLDER = "{{LOCAL_ZONE_NODE_POOLS}}"

#: The regional VPC's CIDR (CDK's ``ec2.Vpc`` default, which the regional
#: stack keeps) and the half of it the Availability Zone subnets never reach:
#: CDK allocates their /24s upward from 10.0.0.0, two per zone.
VPC_CIDR = "10.0.0.0/16"
LOCAL_ZONE_SUBNET_RANGE = "10.0.128.0/17"

#: Prefix length ``gco stacks local-zones add`` allocates (4,091 addresses).
LOCAL_ZONE_DEFAULT_PREFIX_LENGTH = 20

#: AWS accepts /16 to /28 subnets; inside the /17 range that is /17 to /28.
_MIN_PREFIX_LENGTH = 17
_MAX_PREFIX_LENGTH = 28

LOCAL_ZONES_DEFAULTS: dict[str, Any] = {"enabled": False, "zones": []}
_BLOCK_KEYS = frozenset({"enabled", "zones"})
_ZONE_KEYS = frozenset({"zone", "cidr"})

#: ``<region>-<metro>-<n><letter>``, e.g. ``us-east-1-atl-2a``. Wavelength
#: Zones (``us-east-1-wl1-bos-wlz-1``) do not match: Auto Mode cannot use them.
_LOCAL_ZONE_NAME = re.compile(r"^(?P<region>[a-z]{2}(?:-[a-z]+)+-\d+)-[a-z]{3}-\d+[a-z]$")

_NODECLASS_API = ("eks.amazonaws.com", "v1", "NodeClass")
_PART_OF = {"app.kubernetes.io/part-of": "gco"}


class LocalZonesConfigError(ValueError):
    """The cdk.json ``local_zones`` block is malformed."""


def parent_region(zone: object) -> str | None:
    """The Region a Local Zone name belongs to, or ``None`` for anything else."""
    if not isinstance(zone, str):
        return None
    match = _LOCAL_ZONE_NAME.fullmatch(zone)
    return match.group("region") if match else None


def is_local_zone(zone: object) -> bool:
    """Whether ``zone`` is shaped like a Local Zone name."""
    return parent_region(zone) is not None


def regular_availability_zones(zones: Iterable[str], region: str) -> list[str]:
    """``zones`` without the Local Zones and Wavelength Zones of ``region``.

    CDK's Availability Zone lookup returns every zone the account has opted
    into, so opting the account into a Local Zone would otherwise add it to a
    VPC built from the lookup: the VPC would gain subnets there, and EKS would
    be offered one as a control-plane subnet, which it refuses. Those zones'
    names start with ``<region>-``; an Availability Zone's never do. Tokens
    (environment-agnostic synth) and CDK's ``dummy1a`` placeholders pass.
    """
    prefix = f"{region}-"
    return [zone for zone in zones if not zone.startswith(prefix)]


def _network(path: str, value: object) -> ipaddress.IPv4Network:
    if not isinstance(value, str):
        raise LocalZonesConfigError(f"{path} must be an IPv4 CIDR string, got {value!r}")
    try:
        network = ipaddress.IPv4Network(value, strict=True)
    except ValueError as exc:
        raise LocalZonesConfigError(f"{path} {value!r} is not an IPv4 network: {exc}") from exc
    if not _MIN_PREFIX_LENGTH <= network.prefixlen <= _MAX_PREFIX_LENGTH:
        raise LocalZonesConfigError(
            f"{path} {value} must be a /{_MIN_PREFIX_LENGTH} to /{_MAX_PREFIX_LENGTH} network"
        )
    if not network.subnet_of(ipaddress.IPv4Network(LOCAL_ZONE_SUBNET_RANGE)):
        raise LocalZonesConfigError(
            f"{path} {value} must sit inside {LOCAL_ZONE_SUBNET_RANGE}, the part of the "
            f"regional VPC ({VPC_CIDR}) that its Availability Zone subnets never use"
        )
    return network


def _check_keys(path: str, block: Mapping[str, Any], allowed: frozenset[str]) -> None:
    for key in block:
        if isinstance(key, str) and key.startswith("_comment"):
            continue
        if key not in allowed:
            raise LocalZonesConfigError(
                f"{path}.{key} is not a {path} key (allowed: {', '.join(sorted(allowed))})"
            )


def validate_local_zones_config(
    raw: object, *, regions: Iterable[str] | None = None
) -> dict[str, Any]:
    """Validate the ``local_zones`` block and return it normalized.

    Returns ``{"enabled": bool, "zones": [{"zone": str, "cidr": str}, ...]}``.
    An absent block is off. Each zone must be a Local Zone name, listed once;
    each CIDR a /17 to /28 network inside :data:`LOCAL_ZONE_SUBNET_RANGE` that
    overlaps no other zone's. With ``regions`` (the regional deployment
    Regions), every zone's parent Region must be one of them, so a zone can
    never be configured for a Region GCO does not deploy.
    """
    path = LOCAL_ZONES_CONTEXT_KEY
    if raw is None:
        return {"enabled": False, "zones": []}
    if not isinstance(raw, Mapping):
        raise LocalZonesConfigError(f"{path} must be an object, got {raw!r}")
    _check_keys(path, raw, _BLOCK_KEYS)
    enabled = raw.get("enabled", False)
    if type(enabled) is not bool:
        raise LocalZonesConfigError(f"{path}.enabled must be true or false, got {enabled!r}")
    entries = raw.get("zones", [])
    if not isinstance(entries, list):
        raise LocalZonesConfigError(f"{path}.zones must be a list, got {entries!r}")
    deployed = None if regions is None else {str(region) for region in regions}
    zones: list[dict[str, str]] = []
    networks: list[tuple[str, ipaddress.IPv4Network]] = []
    for index, entry in enumerate(entries):
        entry_path = f"{path}.zones[{index}]"
        if not isinstance(entry, Mapping):
            raise LocalZonesConfigError(f"{entry_path} must be an object, got {entry!r}")
        _check_keys(entry_path, entry, _ZONE_KEYS)
        zone = entry.get("zone")
        region = parent_region(zone)
        if region is None:
            raise LocalZonesConfigError(
                f"{entry_path}.zone must be a Local Zone name such as us-west-2-lax-1a, "
                f"got {zone!r}"
            )
        assert isinstance(zone, str)  # parent_region accepted it
        if any(existing["zone"] == zone for existing in zones):
            raise LocalZonesConfigError(f"{entry_path}.zone {zone} is listed twice")
        if deployed is not None and region not in deployed:
            raise LocalZonesConfigError(
                f"{entry_path}.zone {zone} belongs to {region}, which is not in "
                "deployment_regions.regional; add the Region or remove the zone"
            )
        if "cidr" not in entry:
            raise LocalZonesConfigError(f"{entry_path}.cidr is required")
        network = _network(f"{entry_path}.cidr", entry["cidr"])
        for other_zone, other in networks:
            if network.overlaps(other):
                raise LocalZonesConfigError(
                    f"{entry_path}.cidr {network} overlaps {other} of {other_zone}"
                )
        networks.append((zone, network))
        zones.append({"zone": zone, "cidr": str(network)})
    return {"enabled": enabled, "zones": zones}


def local_zones_for_region(config: Mapping[str, Any], region: str) -> list[dict[str, str]]:
    """The zones a validated block deploys in ``region`` (none while it is off)."""
    if not config.get("enabled"):
        return []
    return [dict(zone) for zone in config.get("zones", []) if parent_region(zone["zone"]) == region]


def allocate_local_zone_cidr(
    used: Iterable[str], prefix_length: int = LOCAL_ZONE_DEFAULT_PREFIX_LENGTH
) -> str:
    """The highest free network of ``prefix_length`` inside :data:`LOCAL_ZONE_SUBNET_RANGE`.

    ``used`` holds the CIDRs already configured; allocation runs downward
    from the top of the range, the end farthest from the Availability Zone
    subnets.
    """
    if not _MIN_PREFIX_LENGTH <= prefix_length <= _MAX_PREFIX_LENGTH:
        raise ValueError(f"prefix length must be {_MIN_PREFIX_LENGTH} to {_MAX_PREFIX_LENGTH}")
    taken = [ipaddress.IPv4Network(cidr, strict=False) for cidr in used]
    candidates = list(
        ipaddress.IPv4Network(LOCAL_ZONE_SUBNET_RANGE).subnets(new_prefix=prefix_length)
    )
    for candidate in reversed(candidates):
        if not any(candidate.overlaps(other) for other in taken):
            return str(candidate)
    raise ValueError(f"no free /{prefix_length} is left in {LOCAL_ZONE_SUBNET_RANGE}")


# ---------------------------------------------------------------------------
# The NodeClass and NodePools of each zone (48-nodepool-local-zones.yaml)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LocalZoneNodeClass:
    """What a zone's NodeClass points at; CloudFormation tokens at synth.

    ``role`` is the cluster's Auto Mode node role (by name), which already
    has the access entry nodes join with; ``security_group_id`` is the cluster
    security group the built-in ``default`` NodeClass uses too.
    """

    zone: str
    role: str
    subnet_id: str
    security_group_id: str


def node_class_name(zone: str) -> str:
    """The NodeClass of a zone's NodePools."""
    return f"local-zone-{zone}"


def node_pool_name(zone: str, pool: str) -> str:
    """The ``cpu`` or ``gpu`` NodePool of a zone."""
    return f"local-zone-{zone}-{pool}"


def local_zone_taint(zone: str) -> dict[str, str]:
    """The taint every node of a zone carries."""
    return {"key": LOCAL_ZONE_LABEL, "value": zone, "effect": "NoSchedule"}


def _metadata(name: str, zone: str) -> dict[str, Any]:
    return {"name": name, "labels": {**_PART_OF, LOCAL_ZONE_LABEL: zone}}


def local_zone_node_class(spec: LocalZoneNodeClass) -> dict[str, Any]:
    """The Auto Mode NodeClass that launches nodes into the zone's subnet only."""
    group, version, kind = _NODECLASS_API
    return {
        "apiVersion": f"{group}/{version}",
        "kind": kind,
        "metadata": _metadata(node_class_name(spec.zone), spec.zone),
        "spec": {
            "role": spec.role,
            "subnetSelectorTerms": [{"id": spec.subnet_id}],
            "securityGroupSelectorTerms": [{"id": spec.security_group_id}],
        },
    }


#: What each zone's NodePools launch: rendered by :func:`local_zone_node_pools`
#: and applied to EC2 instance types by :func:`local_zone_pool_for`, so the
#: check and the pools cannot drift apart. Architectures are Kubernetes'
#: names (``amd64``), which EC2 calls ``x86_64``.
LOCAL_ZONE_CPU_CATEGORIES = ("c", "m", "r")
LOCAL_ZONE_CPU_ARCHITECTURES = ("amd64", "arm64")
LOCAL_ZONE_GPU_MANUFACTURER = "nvidia"
LOCAL_ZONE_GPU_ARCHITECTURES = ("amd64",)
_EC2_ARCHITECTURES = {"x86_64": "amd64", "arm64": "arm64"}
#: An instance family's leading letters, EKS Auto Mode's instance category.
_INSTANCE_CATEGORY_RE = re.compile(r"[a-z]+")


def local_zone_node_pools(zone: str) -> list[dict[str, Any]]:
    """The zone's CPU and NVIDIA GPU NodePools.

    They mirror ``cpu-general-pool`` and ``gpu-x86-pool`` (labels, limits,
    ``WhenEmpty`` consolidation) so a manifest written for the Region's pools
    fits them, plus the zone requirement, label and taint. The GPU pool names
    no instance families: a zone offers few, and Auto Mode only launches the
    ones it does.
    """
    group, _, kind = _NODECLASS_API
    zone_requirement = {"key": ZONE_LABEL, "operator": "In", "values": [zone]}
    capacity_types = {
        "key": "karpenter.sh/capacity-type",
        "operator": "In",
        "values": ["on-demand", "spot"],
    }

    def pool(
        suffix: str,
        labels: dict[str, str],
        requirements: list[dict[str, Any]],
        taints: list[dict[str, str]],
        budget: str,
    ) -> dict[str, Any]:
        return {
            "apiVersion": "karpenter.sh/v1",
            "kind": "NodePool",
            "metadata": _metadata(node_pool_name(zone, suffix), zone),
            "spec": {
                "template": {
                    "metadata": {"labels": {**labels, "project": "gco", LOCAL_ZONE_LABEL: zone}},
                    "spec": {
                        "nodeClassRef": {
                            "group": group,
                            "kind": kind,
                            "name": node_class_name(zone),
                        },
                        "requirements": [zone_requirement, *requirements, capacity_types],
                        "taints": [*taints, local_zone_taint(zone)],
                    },
                },
                "limits": {"cpu": "1000", "memory": "4000Gi"},
                "disruption": {
                    "consolidationPolicy": "WhenEmpty",
                    "consolidateAfter": "30s",
                    "budgets": [{"nodes": budget}],
                },
            },
        }

    return [
        pool(
            "cpu",
            {"workload-type": "cpu"},
            [
                {
                    "key": "eks.amazonaws.com/instance-category",
                    "operator": "In",
                    "values": list(LOCAL_ZONE_CPU_CATEGORIES),
                },
                {
                    "key": "kubernetes.io/arch",
                    "operator": "In",
                    "values": list(LOCAL_ZONE_CPU_ARCHITECTURES),
                },
                {"key": "eks.amazonaws.com/instance-gpu-count", "operator": "DoesNotExist"},
            ],
            [],
            "20%",
        ),
        pool(
            "gpu",
            {"workload-type": "gpu", "arch": "x86_64"},
            [
                {
                    "key": "eks.amazonaws.com/instance-gpu-manufacturer",
                    "operator": "In",
                    "values": [LOCAL_ZONE_GPU_MANUFACTURER],
                },
                {
                    "key": "kubernetes.io/arch",
                    "operator": "In",
                    "values": list(LOCAL_ZONE_GPU_ARCHITECTURES),
                },
            ],
            [{"key": "nvidia.com/gpu", "value": "true", "effect": "NoSchedule"}],
            "10%",
        ),
    ]


def instance_category(instance_type: str) -> str:
    """EKS Auto Mode's ``eks.amazonaws.com/instance-category``: the family's leading letters."""
    match = _INSTANCE_CATEGORY_RE.match(instance_type.split(".", 1)[0])
    return match.group(0) if match else ""


def local_zone_pool_for(record: Mapping[str, Any]) -> str | None:
    """``cpu`` or ``gpu``: the Local Zone NodePool that launches an instance type, or ``None``.

    ``record`` is the type's ``ec2:DescribeInstanceTypes`` entry, judged by
    the pools' requirements: an NVIDIA GPU on a GPU architecture for the GPU
    pool; no GPU, a CPU category and a CPU architecture for the CPU pool.
    """
    processor = record.get("ProcessorInfo")
    architectures = {
        _EC2_ARCHITECTURES.get(str(name))
        for name in (processor or {}).get("SupportedArchitectures", [])
    }
    gpus = (record.get("GpuInfo") or {}).get("Gpus", [])
    if gpus:
        nvidia = any(
            str(gpu.get("Manufacturer", "")).lower() == LOCAL_ZONE_GPU_MANUFACTURER for gpu in gpus
        )
        return "gpu" if nvidia and architectures & set(LOCAL_ZONE_GPU_ARCHITECTURES) else None
    category = instance_category(str(record.get("InstanceType", "")))
    if category in LOCAL_ZONE_CPU_CATEGORIES and architectures & set(LOCAL_ZONE_CPU_ARCHITECTURES):
        return "cpu"
    return None


def probe_gp3(ec2_client: Any, zone: str) -> bool | None:
    """Whether EC2 offers gp3 EBS volumes in ``zone``; ``None`` when it cannot tell.

    A ``CreateVolume`` dry run creates nothing, but EC2 validates the volume
    type against the zone first: it answers ``DryRunOperation`` when the
    request would succeed and ``VolumeTypeNotAvailableInZone`` when the zone
    lacks the type. Any other answer (``InvalidZone.NotFound`` for a zone the
    account is not opted in to, ``UnauthorizedOperation`` without
    ``ec2:CreateVolume``, an unreachable endpoint) is ``None``.
    """
    try:
        ec2_client.create_volume(AvailabilityZone=zone, VolumeType="gp3", Size=1, DryRun=True)
    except Exception as exc:  # botocore's ClientError, read by its error code
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
        if code == "DryRunOperation":
            return True
        if code == "VolumeTypeNotAvailableInZone":
            return False
    return None


def render_local_zone_manifests(node_classes: Sequence[LocalZoneNodeClass]) -> str:
    """The ``{{LOCAL_ZONE_NODE_POOLS}}`` replacement: each zone's NodeClass, then its pools.

    The placeholder sits in a comment line of 48-nodepool-local-zones.yaml,
    so the text starts with a line break that ends the comment.
    """
    documents: list[dict[str, Any]] = []
    for spec in node_classes:
        documents.append(local_zone_node_class(spec))
        documents.extend(local_zone_node_pools(spec.zone))
    return "\n" + yaml.safe_dump_all(documents, sort_keys=False, default_flow_style=False)


# ---------------------------------------------------------------------------
# Placing a submission's pods (gco jobs submit --local-zone / --allow-local-zones)
# ---------------------------------------------------------------------------

#: The preferred node affinity ``--allow-local-zones`` adds: a node outside
#: every Local Zone first. kube-scheduler scores existing nodes by it, and
#: Karpenter treats the heaviest preference as required until no NodePool can
#: satisfy it, so a Local Zone node is launched only when the Region's own
#: zones cannot place the pod.
LOCAL_ZONE_OVERFLOW_PREFERENCE: dict[str, Any] = {
    "weight": 100,
    "preference": {"matchExpressions": [{"key": LOCAL_ZONE_LABEL, "operator": "DoesNotExist"}]},
}

#: Tolerates the taint of every Local Zone (``--allow-local-zones``).
LOCAL_ZONE_ANY_TOLERATION: dict[str, str] = {
    "key": LOCAL_ZONE_LABEL,
    "operator": "Exists",
    "effect": "NoSchedule",
}


def _name(manifest: Mapping[str, Any]) -> str:
    metadata = manifest.get("metadata")
    name = metadata.get("name") if isinstance(metadata, Mapping) else None
    return str(name) if name else "?"


def tolerates_local_zone(tolerations: object, zone: str | None = None) -> bool:
    """Whether ``tolerations`` tolerate the taint of ``zone`` (of every zone when ``None``)."""
    for toleration in tolerations if isinstance(tolerations, list) else []:
        if not isinstance(toleration, Mapping):
            continue
        key = toleration.get("key")
        operator = toleration.get("operator", "Equal")
        if toleration.get("effect", "") not in ("", "NoSchedule"):
            continue
        if operator == "Exists" and key in (None, "", LOCAL_ZONE_LABEL):
            return True
        if zone is not None and key == LOCAL_ZONE_LABEL and toleration.get("value") == zone:
            return True
    return False


def _placed_pod_specs(
    manifests: list[dict[str, Any]], flag: str
) -> list[tuple[str, dict[str, Any]]]:
    """``(label, pod spec)`` for every manifest with pods; refuses kinds it cannot place."""
    # Imported here so the CDK stacks, which only render NodePools, never load
    # the admission module.
    from gco.job_admission import PODLESS_KINDS, SANDBOX_TEMPLATE_KINDS, pod_template

    kinds_text = f"{', '.join(SANDBOX_TEMPLATE_KINDS[:-1])} or {SANDBOX_TEMPLATE_KINDS[-1]}"
    placed: list[tuple[str, dict[str, Any]]] = []
    for manifest in manifests:
        kind = manifest.get("kind")
        if kind in PODLESS_KINDS:
            continue
        label = f"{kind} {_name(manifest)}"
        if kind == "TrainJob":
            raise ValueError(
                f"{label}: {flag} cannot reach the pods its training runtime creates; add the "
                f"{LOCAL_ZONE_LABEL} toleration and node selector in its podTemplateOverrides"
            )
        _, pod_spec = pod_template(manifest)
        if pod_spec is None:
            raise ValueError(f"{label}: {flag} applies to {kinds_text} manifests")
        for field, expected in (("nodeSelector", dict), ("tolerations", list)):
            if not isinstance(pod_spec.get(field, expected()), expected):
                raise ValueError(f"{label}: {field} must be a {expected.__name__}")
        placed.append((label, pod_spec))
    if not placed:
        raise ValueError(f"{flag} found nothing to place: none of the manifests has pods")
    return placed


def apply_local_zone(manifests: list[dict[str, Any]], zone: str) -> None:
    """Pin every pod a submission creates to one Local Zone (``--local-zone``).

    Adds the ``topology.kubernetes.io/zone`` node selector and the toleration
    for that zone's taint. Refuses a zone name that is not a Local Zone's, a
    pod that already selects another zone, and kinds without a pod template.
    """
    if not is_local_zone(zone):
        raise ValueError(
            f"--local-zone needs a Local Zone name such as us-west-2-lax-1a, not {zone!r}"
        )
    for label, pod_spec in _placed_pod_specs(manifests, "--local-zone"):
        selector = pod_spec.setdefault("nodeSelector", {})
        for key in (ZONE_LABEL, LOCAL_ZONE_LABEL):
            if selector.get(key) not in (None, zone):
                raise ValueError(
                    f"{label} selects {key}={selector[key]}; remove it or drop --local-zone"
                )
        selector[ZONE_LABEL] = zone
        tolerations = pod_spec.setdefault("tolerations", [])
        if not tolerates_local_zone(tolerations, zone):
            tolerations.append({**local_zone_taint(zone), "operator": "Equal"})


def apply_local_zone_overflow(manifests: list[dict[str, Any]]) -> None:
    """Let every pod a submission creates overflow into a Local Zone (``--allow-local-zones``).

    Adds the toleration for every zone's taint and
    :data:`LOCAL_ZONE_OVERFLOW_PREFERENCE`, so the pods still prefer the
    Region's Availability Zones. A pod that selects a zone already is refused:
    use ``--local-zone`` to pin one to a Local Zone.
    """
    for label, pod_spec in _placed_pod_specs(manifests, "--allow-local-zones"):
        selected = pod_spec.get("nodeSelector", {}).get(ZONE_LABEL)
        if selected is not None:
            raise ValueError(
                f"{label} selects {ZONE_LABEL}={selected}, so it cannot overflow to another "
                "zone; drop the selector, or pin a Local Zone with --local-zone"
            )
        tolerations = pod_spec.setdefault("tolerations", [])
        if not tolerates_local_zone(tolerations):
            tolerations.append(dict(LOCAL_ZONE_ANY_TOLERATION))
        affinity = pod_spec.setdefault("affinity", {})
        node_affinity = (
            affinity.setdefault("nodeAffinity", {}) if isinstance(affinity, dict) else None
        )
        if not isinstance(node_affinity, dict):
            raise ValueError(f"{label}: affinity.nodeAffinity must be a mapping")
        preferred = node_affinity.setdefault("preferredDuringSchedulingIgnoredDuringExecution", [])
        if not isinstance(preferred, list):
            raise ValueError(
                f"{label}: nodeAffinity.preferredDuringSchedulingIgnoredDuringExecution must be a list"
            )
        if LOCAL_ZONE_OVERFLOW_PREFERENCE not in preferred:
            preferred.append(
                {
                    "weight": LOCAL_ZONE_OVERFLOW_PREFERENCE["weight"],
                    "preference": {
                        "matchExpressions": [{"key": LOCAL_ZONE_LABEL, "operator": "DoesNotExist"}]
                    },
                }
            )


def apply_local_zone_placement(
    manifests: list[dict[str, Any]], *, local_zone: str | None, allow_local_zones: bool
) -> None:
    """Apply ``--local-zone`` or ``--allow-local-zones`` (at most one); neither changes nothing."""
    if local_zone and allow_local_zones:
        raise ValueError(
            "--local-zone pins pods to one Local Zone and --allow-local-zones lets them "
            "overflow into any; use one of them"
        )
    if local_zone:
        apply_local_zone(manifests, local_zone)
    elif allow_local_zones:
        apply_local_zone_overflow(manifests)


def local_zone_submit_region(local_zone: str | None, region: str | None) -> str | None:
    """The Region a submission goes to: a ``--local-zone`` names its own.

    Returns ``region`` unchanged without a zone. With one, the zone's parent
    Region, which ``region`` must equal when it is given.
    """
    if not local_zone:
        return region
    parent = parent_region(local_zone)
    if parent is None:
        raise ValueError(
            f"--local-zone needs a Local Zone name such as us-west-2-lax-1a, not {local_zone!r}"
        )
    if region and region != parent:
        raise ValueError(f"--local-zone {local_zone} is a Local Zone of {parent}, not of {region}")
    return parent
