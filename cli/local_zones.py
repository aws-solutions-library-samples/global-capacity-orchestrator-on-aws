"""EC2 lookups, the readiness check and the account opt-in behind ``gco stacks local-zones``.

``list`` reads every Local Zone of a Region with its zone group and opt-in
status, and for an opted-in zone whether it offers gp3 and the instance
families it offers; ``check`` judges whether zones will work with GCO
(:func:`check_local_zone`); ``add`` runs that check around opting the account
in to a zone's group. Opting in is account-wide and AWS Support must be asked
to undo it, so the command confirms first. See docs/LOCAL_ZONES.md.

EC2 answers for a Local Zone's EBS volume types and instance types only once
the account is opted in to its group; for any other zone it reports the zone
as not existing, so those checks read ``unknown`` until then.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

import boto3

from gco.local_zones import (
    LocalZonesConfigError,
    local_zone_pool_for,
    node_pool_name,
    parent_region,
    probe_gp3,
    validate_local_zones_config,
)

#: Check statuses. ``fail`` means the zone cannot work with GCO as asked;
#: ``unknown`` means EC2 could not answer (the account is not opted in, or
#: lacks a permission); ``warn`` needs attention but does not stop the zone.
OK, WARN, FAIL, UNKNOWN = "ok", "warn", "fail", "unknown"

#: The checks a zone must pass to work: the rest are advisory.
REQUIRED_CHECKS = ("zone", "opt_in", "gp3", "node_pools")

#: How long ``add`` waits after opting in for EC2 to answer for the zone.
OPT_IN_SETTLE_SECONDS = 300
OPT_IN_POLL_SECONDS = 15


@dataclass(frozen=True)
class ZoneCheck:
    """One finding about one zone."""

    zone: str
    check: str
    status: str
    detail: str

    def as_row(self) -> dict[str, str]:
        return asdict(self)


def describe_local_zones(region: str, zones: list[str] | None = None) -> list[dict[str, Any]]:
    """The Local Zones of ``region`` (or just ``zones``), opted in or not, sorted by name.

    Each is ``{"zone", "group", "opt_in_status", "type"}``. With ``zones``,
    the filter is by name, so a Wavelength Zone or Availability Zone named
    there comes back too, with its own ``type``.
    """
    ec2 = boto3.client("ec2", region_name=region)
    filters = (
        [{"Name": "zone-name", "Values": list(zones)}]
        if zones
        else [{"Name": "zone-type", "Values": ["local-zone"]}]
    )
    response = ec2.describe_availability_zones(AllAvailabilityZones=True, Filters=filters)
    return sorted(
        (
            {
                "zone": str(zone["ZoneName"]),
                "group": str(zone.get("GroupName", "")),
                "opt_in_status": str(zone.get("OptInStatus", "")),
                "type": str(zone.get("ZoneType", "")),
            }
            for zone in response.get("AvailabilityZones", [])
            if zone.get("ZoneName")
        ),
        key=lambda zone: zone["zone"],
    )


def offered_instance_types(region: str, zone: str) -> list[str]:
    """The instance types EC2 offers in ``zone`` (none for a zone not opted in), sorted."""
    ec2 = boto3.client("ec2", region_name=region)
    offered: set[str] = set()
    paginator = ec2.get_paginator("describe_instance_type_offerings")
    for page in paginator.paginate(
        LocationType="availability-zone",
        Filters=[{"Name": "location", "Values": [zone]}],
    ):
        for offering in page.get("InstanceTypeOfferings", []):
            instance_type = str(offering.get("InstanceType", ""))
            if instance_type:
                offered.add(instance_type)
    return sorted(offered)


def instance_families(region: str, zone: str) -> list[str]:
    """The instance families EC2 offers in ``zone`` (none for a zone not opted in)."""
    return sorted(
        {name.split(".", 1)[0] for name in offered_instance_types(region, zone) if "." in name}
    )


def describe_instance_types(region: str, instance_types: Sequence[str]) -> dict[str, Any]:
    """``ec2:DescribeInstanceTypes`` records by type; a type EC2 does not know is left out.

    Asks for up to 100 types a call; one unknown name fails a whole call, so
    a batch EC2 refuses is asked again one type at a time.
    """
    ec2 = boto3.client("ec2", region_name=region)
    records: dict[str, Any] = {}

    def describe(names: list[str]) -> bool:
        try:
            response = ec2.describe_instance_types(InstanceTypes=names)
        except Exception as exc:  # botocore's ClientError, read by its error code
            code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
            if code == "InvalidInstanceType":
                return False
            raise
        for record in response.get("InstanceTypes", []):
            records[str(record["InstanceType"])] = record
        return True

    names = sorted(set(instance_types))
    for start in range(0, len(names), 100):
        batch = names[start : start + 100]
        if not describe(batch) and len(batch) > 1:
            for name in batch:
                describe([name])
    return records


def zone_supports_gp3(region: str, zone: str) -> bool | None:
    """Whether ``zone`` offers gp3 EBS volumes (:func:`gco.local_zones.probe_gp3`)."""
    return probe_gp3(boto3.client("ec2", region_name=region), zone)


def opt_in_zone_group(region: str, group: str) -> None:
    """Opt the account in to a Local Zone group (every zone of the group)."""
    boto3.client("ec2", region_name=region).modify_availability_zone_group(
        GroupName=group, OptInStatus="opted-in"
    )


def wait_for_opt_in(
    region: str,
    zone: str,
    *,
    timeout_seconds: float = OPT_IN_SETTLE_SECONDS,
    poll_seconds: float = OPT_IN_POLL_SECONDS,
) -> bool:
    """Wait until EC2 answers for a zone after an opt-in; ``False`` on timeout.

    The opt-in shows in ``DescribeAvailabilityZones`` within a minute, but
    EC2 keeps reporting the zone as missing, and lists few or no instance
    types there, for a few minutes more; this waits until the gp3 dry run
    answers and the zone offers an instance type.
    """
    deadline = time.monotonic() + timeout_seconds
    while True:
        found = describe_local_zones(region, [zone])
        opted_in = bool(found) and found[0]["opt_in_status"] == "opted-in"
        if (
            opted_in
            and zone_supports_gp3(region, zone) is not None
            and offered_instance_types(region, zone)
        ):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_seconds)


def _families(instance_types: Iterable[str]) -> str:
    return ", ".join(sorted({name.split(".", 1)[0] for name in instance_types}))


def check_local_zone(
    zone: str,
    *,
    regional: Sequence[str],
    configured: Mapping[str, str],
    cidr: str | None = None,
    instance_types: Sequence[str] = (),
) -> list[ZoneCheck]:
    """Whether ``zone`` will work with GCO, as findings (:data:`REQUIRED_CHECKS` decide).

    * ``name`` and ``zone``: a Local Zone name, of a zone that exists as a
      Local Zone (not a Wavelength Zone) in its Region.
    * ``region``: the zone's Region is in ``deployment_regions.regional``
      (``regional``).
    * ``cidr``: ``cidr``, or the zone's CIDR in ``configured`` (zone to CIDR
      of cdk.json ``local_zones``), passes the block's rules with the other
      zones' CIDRs.
    * ``opt_in``: the account is opted in to the zone's group.
    * ``gp3``: the zone offers gp3 EBS volumes, without which EKS Auto Mode
      launches no node there (:func:`gco.local_zones.probe_gp3`).
    * ``node_pools``: the zone offers an instance type the zone's CPU or GPU
      NodePool launches (:func:`gco.local_zones.local_zone_pool_for`).
    * ``instance_type``: each of ``instance_types`` is offered in the zone
      and launched by one of its NodePools.

    The EC2 checks need the opt-in: until then they read ``unknown``.
    """
    region = parent_region(zone)
    if region is None:
        return [ZoneCheck(zone, "name", FAIL, "not a Local Zone name (such as us-west-2-lax-1a)")]
    checks: list[ZoneCheck] = []
    if region in regional:
        checks.append(ZoneCheck(zone, "region", OK, f"{region} is in deployment_regions.regional"))
    else:
        checks.append(
            ZoneCheck(
                zone,
                "region",
                WARN,
                f"{region} is not in deployment_regions.regional; add it with "
                f"'gco stacks regions add {region}'",
            )
        )
    found = describe_local_zones(region, [zone])
    if not found:
        checks.append(ZoneCheck(zone, "zone", FAIL, f"no zone of {region} has this name"))
        return checks
    details = found[0]
    if details["type"] != "local-zone":
        checks.append(
            ZoneCheck(zone, "zone", FAIL, f"a {details['type']} of {region}, not a Local Zone")
        )
        return checks
    checks.append(
        ZoneCheck(zone, "zone", OK, f"a Local Zone of {region} in zone group {details['group']}")
    )
    checks.extend(_cidr_checks(zone, cidr or configured.get(zone), configured))
    if details["opt_in_status"] != "opted-in":
        checks.append(
            ZoneCheck(
                zone,
                "opt_in",
                UNKNOWN,
                f"the account is not opted in to {details['group']}; EC2 reports a zone's EBS "
                "volume types and instance types only to opted-in accounts, so the checks "
                "below need the opt-in ('gco stacks local-zones add' asks before it opts in)",
            )
        )
        for check in ("gp3", "node_pools", *(f"instance_type:{t}" for t in instance_types)):
            checks.append(ZoneCheck(zone, check, UNKNOWN, "needs the opt-in"))
        return checks
    checks.append(ZoneCheck(zone, "opt_in", OK, f"opted in to {details['group']}"))
    checks.append(_gp3_check(zone, zone_supports_gp3(region, zone)))
    offered = offered_instance_types(region, zone)
    records = describe_instance_types(region, [*offered, *instance_types])
    pools = {name: local_zone_pool_for(records[name]) for name in offered if name in records}
    checks.append(_node_pool_check(zone, pools))
    for instance_type in instance_types:
        checks.append(_instance_type_check(zone, instance_type, offered, records))
    return checks


def _cidr_checks(zone: str, cidr: str | None, configured: Mapping[str, str]) -> list[ZoneCheck]:
    if cidr is None:
        return []
    others = [{"zone": name, "cidr": value} for name, value in configured.items() if name != zone]
    try:
        validate_local_zones_config({"zones": [*others, {"zone": zone, "cidr": cidr}]})
    except LocalZonesConfigError as exc:
        return [ZoneCheck(zone, "cidr", FAIL, str(exc))]
    return [ZoneCheck(zone, "cidr", OK, f"{cidr} fits the VPC and overlaps no other zone")]


def _gp3_check(zone: str, gp3: bool | None) -> ZoneCheck:
    if gp3 is True:
        return ZoneCheck(zone, "gp3", OK, "EC2 offers gp3 EBS volumes here")
    if gp3 is False:
        return ZoneCheck(
            zone,
            "gp3",
            FAIL,
            "the zone offers no gp3 EBS volumes, and EKS Auto Mode gives every node gp3 "
            "volumes, so no node can launch here",
        )
    return ZoneCheck(
        zone,
        "gp3",
        UNKNOWN,
        "EC2 did not answer the gp3 dry run (it needs ec2:CreateVolume, and a few minutes "
        "after an opt-in); run the check again",
    )


def _node_pool_check(zone: str, pools: Mapping[str, str | None]) -> ZoneCheck:
    cpu = [name for name, pool in pools.items() if pool == "cpu"]
    gpu = [name for name, pool in pools.items() if pool == "gpu"]
    if not cpu and not gpu:
        return ZoneCheck(
            zone,
            "node_pools",
            FAIL,
            "the zone offers no instance type either Local Zone NodePool launches "
            "(c, m or r instances; NVIDIA GPU instances on x86)",
        )
    parts = [
        f"{node_pool_name(zone, 'cpu')}: {_families(cpu) or 'none'}",
        f"{node_pool_name(zone, 'gpu')}: {_families(gpu) or 'none'}",
    ]
    return ZoneCheck(zone, "node_pools", OK if cpu and gpu else WARN, "; ".join(parts))


def _instance_type_check(
    zone: str, instance_type: str, offered: Sequence[str], records: Mapping[str, Any]
) -> ZoneCheck:
    check = f"instance_type:{instance_type}"
    if instance_type not in records:
        return ZoneCheck(zone, check, FAIL, "EC2 knows no such instance type")
    if instance_type not in offered:
        return ZoneCheck(zone, check, FAIL, "not offered in this zone")
    pool = local_zone_pool_for(records[instance_type])
    if pool is None:
        return ZoneCheck(
            zone,
            check,
            FAIL,
            "offered here, but neither Local Zone NodePool launches it (the CPU pool takes "
            "c, m and r instances without GPUs, the GPU pool NVIDIA GPUs on x86); a "
            "capacity reservation for it can still run here through 'gco nodepools'",
        )
    return ZoneCheck(zone, check, OK, f"offered here and launched by {node_pool_name(zone, pool)}")


def zone_verdict(checks: Sequence[ZoneCheck]) -> str:
    """``ready``, ``not-ready`` (a check failed) or ``unconfirmed`` (a required check is unknown)."""
    if any(check.status == FAIL for check in checks):
        return "not-ready"
    statuses = {check.check: check.status for check in checks}
    if all(statuses.get(name) in (OK, WARN) for name in REQUIRED_CHECKS):
        return "ready"
    return "unconfirmed"
